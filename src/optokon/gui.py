"""
Optokon PM-4212 Live Monitor GUI

A PyQt5-based graphical interface for real-time monitoring of optical power
from an Optokon PM-4212 power meter with 4-channel display and live plotting.

Acquisition and rendering are deliberately decoupled:

- A worker thread talks to the instrument as fast as it will answer, so the
  Qt event loop never blocks on serial I/O.
- The chart scrolls on its own fixed-rate clock, holding the last known value
  when a reply is late or dropped. The trace therefore advances smoothly
  instead of freezing and then jumping when the next reading lands.
"""

import sys
import time
import logging
import numpy as np
import pyqtgraph as pg
from PyQt5.QtWidgets import (
    QApplication,
    QWidget,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QLineEdit,
    QFrame,
)
from PyQt5.QtCore import (
    QTimer,
    QThread,
    QObject,
    QMetaObject,
    pyqtSignal,
    pyqtSlot,
    Qt,
)
from PyQt5.QtGui import QFont

from .optokon_PM4212 import OptokonPM4212

# Configure logging
logger = logging.getLogger(__name__)


class PowerMeterWorker(QObject):
    """
    Owns the serial connection and polls the meter on a worker thread.

    All serial access happens in the thread this object is moved to; the GUI
    interacts with it only through queued signals and slots.

    Polling is self-rescheduling rather than driven by a fixed-period timer:
    each cycle asks for the next one after whatever time is left of the
    requested interval, with a small floor. A meter that answers quickly is
    polled at the requested rate; one that answers slowly is polled back to
    back instead of accumulating a phase offset against a fixed clock.
    """

    connected = pyqtSignal(str)  # device info
    connection_failed = pyqtSignal(str)  # error message
    disconnected = pyqtSignal()
    reading = pyqtSignal(list)  # power values in dBm
    read_failed = pyqtSignal()  # a poll produced no usable reading

    MIN_POLL_INTERVAL_MS = 5  # Floor between consecutive polls

    def __init__(self, interval_ms: int, parent=None):
        super().__init__(parent)
        self.interval_ms = interval_ms
        self.meter = None
        self._timer = None

    @pyqtSlot(str)
    def start(self, port: str):
        """Open the port and begin polling. Runs on the worker thread."""
        try:
            self.meter = OptokonPM4212(port)
            if not self.meter.connect():
                self.meter = None
                self.connection_failed.emit(f"Failed to connect to {port}")
                return
            info = self.meter.get_device_info() or "unknown device"
        except Exception as e:
            logger.error(f"Connection error: {e}")
            self.meter = None
            self.connection_failed.emit(str(e))
            return

        logger.info(f"Connected to device: {info}")
        self.connected.emit(str(info))

        # The timer is created here so that it belongs to the worker thread
        # and therefore fires (and blocks) off the GUI thread.
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._poll)
        self._timer.start(0)

    @pyqtSlot()
    def stop(self):
        """Stop polling and close the port. Runs on the worker thread."""
        if self._timer is not None:
            self._timer.stop()
            self._timer.deleteLater()
            self._timer = None
        if self.meter is not None:
            self.meter.disconnect()
            self.meter = None
        logger.info("Disconnected from device")
        self.disconnected.emit()

    def _poll(self):
        """Perform one read/parse cycle, publish it, and schedule the next."""
        if self.meter is None:
            return

        started = time.monotonic()
        try:
            readings = self.meter.read_power()
        except Exception as e:
            logger.error(f"Error reading power: {e}")
            readings = []

        if readings and len(readings) >= OptokonPM4212.NUM_CHANNELS:
            self.reading.emit(list(readings))
        else:
            logger.warning(f"Invalid reading: {readings}")
            self.read_failed.emit()

        if self._timer is None:  # stop() ran while we were reading
            return
        elapsed_ms = (time.monotonic() - started) * 1000.0
        self._timer.start(
            max(self.MIN_POLL_INTERVAL_MS, int(self.interval_ms - elapsed_ms))
        )


class PowerMeterGUI(QWidget):
    """
    Live monitoring GUI for Optokon PM-4212 optical power meter.

    Features:
    - Real-time power display for 4 channels
    - Live waveform plotting with a smooth, constant-rate time axis
    - Configurable serial port and update interval
    - Colour-coded display for each channel
    - Acquisition rate / dropped-read indicator
    """

    # Display parameters
    DEFAULT_PORT = "COM10"
    UPDATE_INTERVAL_MS = 100  # Requested instrument polling interval
    REDRAW_INTERVAL_MS = 50  # Chart scroll interval (20 fps)
    HISTORY_SECONDS = 10.0  # Width of the scrolling time window
    LABEL_INTERVAL_MS = 200  # Numeric readout refresh (5 Hz, readable digits)
    STATUS_INTERVAL_MS = 1000  # Acquisition-rate indicator refresh
    NOISE_FLOOR = -80.0  # dBm

    MAX_HISTORY_POINTS = int(HISTORY_SECONDS * 1000 / REDRAW_INTERVAL_MS)

    # Channel colours (RGBA)
    CHANNEL_COLOURS = [
        "#FF5555",  # Red
        "#55FF55",  # Green
        "#5555FF",  # Blue
        "#FFB555",  # Orange
    ]

    # Signals used to drive the worker across the thread boundary
    request_start = pyqtSignal(str)
    request_stop = pyqtSignal()

    def __init__(self):
        """Initialise the GUI application."""
        super().__init__()
        logger.info("Initialising PowerMeterGUI")

        self.setMaximumHeight(200)
        self.setMaximumWidth(600)

        # Scrolling history, advanced at a constant rate by the redraw timer
        self.data_history = [
            np.full(self.MAX_HISTORY_POINTS, self.NOISE_FLOOR) for _ in range(4)
        ]
        # Time axis in seconds, ending at "now"
        self.time_axis = (
            np.arange(-self.MAX_HISTORY_POINTS + 1, 1)
            * self.REDRAW_INTERVAL_MS
            / 1000.0
        )

        self.current = [self.NOISE_FLOOR] * 4  # Last value received from the meter
        self.have_data = False
        self.is_connected = False
        self.n_readings = 0
        self.n_dropped = 0

        self.initUI()

        # Worker thread performing all serial I/O
        self.thread = QThread(self)
        self.worker = PowerMeterWorker(self.UPDATE_INTERVAL_MS)
        self.worker.moveToThread(self.thread)
        self.request_start.connect(self.worker.start)
        self.request_stop.connect(self.worker.stop)
        self.worker.reading.connect(self.on_reading)
        self.worker.read_failed.connect(self.on_read_failed)
        self.worker.connected.connect(self.on_connected)
        self.worker.connection_failed.connect(self.on_connection_failed)
        self.worker.disconnected.connect(self.on_disconnected)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.start()

        # Chart scroll clock. Runs whether or not a reading has arrived, so
        # the trace advances at a constant rate and late replies show up as a
        # short flat segment rather than a stall followed by a jump.
        self.redraw_timer = QTimer(self)
        self.redraw_timer.setTimerType(Qt.PreciseTimer)
        self.redraw_timer.timeout.connect(self.refresh_plot)
        self.redraw_timer.start(self.REDRAW_INTERVAL_MS)

        # Numeric readouts refresh more slowly than the chart: at 10-20 Hz the
        # trailing digits are an unreadable blur.
        self.label_timer = QTimer(self)
        self.label_timer.timeout.connect(self.refresh_labels)
        self.label_timer.start(self.LABEL_INTERVAL_MS)

        self.status_timer = QTimer(self)
        self.status_timer.timeout.connect(self.refresh_status)
        self.status_timer.start(self.STATUS_INTERVAL_MS)

        logger.debug("GUI initialisation complete")

    def initUI(self):
        """Construct the user interface."""
        self.setWindowTitle("Optokon PM-4212 Live Monitor")
        self.resize(1000, 700)
        main_layout = QHBoxLayout()

        # --- LEFT PANEL: Controls & Numeric Displays ---
        left_panel = QVBoxLayout()

        # Connection control area
        conn_layout = QHBoxLayout()
        self.port_input = QLineEdit(self.DEFAULT_PORT)
        self.btn_connect = QPushButton("Connect")
        self.btn_connect.clicked.connect(self.toggle_connection)
        conn_layout.addWidget(QLabel("Port:"))
        conn_layout.addWidget(self.port_input)
        conn_layout.addWidget(self.btn_connect)
        left_panel.addLayout(conn_layout)

        # Digital power displays for each channel
        logger.debug("Creating channel display widgets")
        self.channel_labels = []
        for i in range(4):
            frame = QFrame()
            frame.setFrameShape(QFrame.Box)
            frame.setLineWidth(2)
            f_layout = QVBoxLayout(frame)

            # Channel label
            label = QLabel(f"PORT {i + 1}")
            label.setFont(QFont("Arial", 12, QFont.Bold))

            # Power value display
            val = QLabel(f"{self.NOISE_FLOOR:.2f} dBm")
            val.setFont(QFont("Courier", 24, QFont.Bold))
            val.setStyleSheet(f"color: {self.CHANNEL_COLOURS[i]};")

            f_layout.addWidget(label)
            f_layout.addWidget(val)
            self.channel_labels.append(val)
            left_panel.addWidget(frame)

        # Acquisition health indicator
        self.status_label = QLabel("idle")
        self.status_label.setFont(QFont("Arial", 9))
        self.status_label.setStyleSheet("color: #888888;")
        left_panel.addWidget(self.status_label)

        left_panel.addStretch()
        main_layout.addLayout(left_panel, 1)

        # --- RIGHT PANEL: Live Waveform Chart ---
        logger.debug("Creating waveform plot")
        self.graphWidget = pg.PlotWidget()
        self.graphWidget.setBackground("k")  # Black background
        self.graphWidget.showGrid(x=True, y=True, alpha=0.3)
        self.graphWidget.setLabel("left", "Power", units="dBm")
        self.graphWidget.setLabel("bottom", "Time", units="s")
        self.graphWidget.setYRange(-60, 10)  # Typical Optokon range
        self.graphWidget.setXRange(-self.HISTORY_SECONDS, 0)
        self.graphWidget.setTitle("Real-time Power Monitor")

        # Create plot curves for the 4 ports
        self.curves = []
        for i in range(4):
            curve = self.graphWidget.plot(
                pen=pg.mkPen(self.CHANNEL_COLOURS[i], width=2)
            )
            self.curves.append(curve)

        main_layout.addWidget(self.graphWidget, 3)
        self.setLayout(main_layout)

        logger.debug("UI construction complete")

    def toggle_connection(self):
        """Toggle connection to the device."""
        self.btn_connect.setEnabled(False)
        if self.is_connected:
            self.request_stop.emit()
        else:
            self.request_start.emit(self.port_input.text())

    @pyqtSlot(str)
    def on_connected(self, info: str):
        """Worker reported a successful connection."""
        self.is_connected = True
        self.have_data = False
        self.n_readings = 0
        self.n_dropped = 0
        for history in self.data_history:
            history.fill(self.NOISE_FLOOR)
        self.btn_connect.setText("Disconnect")
        self.btn_connect.setEnabled(True)
        self.port_input.setEnabled(False)
        self.graphWidget.setTitle(f"Real-time Power Monitor — {info}")

    @pyqtSlot(str)
    def on_connection_failed(self, message: str):
        """Worker could not open the port."""
        logger.error(message)
        self.is_connected = False
        self.btn_connect.setText("Connect")
        self.btn_connect.setEnabled(True)
        self.port_input.setEnabled(True)
        self.port_input.setText("ERROR")
        self.status_label.setText("connection failed")

    @pyqtSlot()
    def on_disconnected(self):
        """Worker closed the port."""
        self.is_connected = False
        self.have_data = False
        self.btn_connect.setText("Connect")
        self.btn_connect.setEnabled(True)
        self.port_input.setEnabled(True)
        self.graphWidget.setTitle("Real-time Power Monitor")
        self.status_label.setText("idle")

    @pyqtSlot(list)
    def on_reading(self, readings):
        """
        Store the newest reading.

        Values not yet drawn are simply overwritten, so the display always
        shows the present rather than working through a backlog.
        """
        self.current = readings
        self.have_data = True
        self.n_readings += 1

    @pyqtSlot()
    def on_read_failed(self):
        """A poll produced nothing usable; the last value is held."""
        self.n_dropped += 1

    def refresh_plot(self):
        """
        Advance the scrolling history by one step and redraw.

        Runs on its own clock regardless of when readings arrive, so the
        chart scrolls at a constant rate.
        """
        if not (self.is_connected and self.have_data):
            return

        for i in range(4):
            history = self.data_history[i]
            history[:-1] = history[1:]  # Scroll left in place
            history[-1] = self.current[i]  # Hold the last known value
            self.curves[i].setData(self.time_axis, history)

    def refresh_labels(self):
        """Update the numeric readouts at a human-readable rate."""
        if not self.have_data:
            return
        for i in range(4):
            text = f"{self.current[i]:.2f} dBm"
            if self.channel_labels[i].text() != text:
                self.channel_labels[i].setText(text)

    def refresh_status(self):
        """Report the achieved acquisition rate and any dropped reads."""
        if not self.is_connected:
            return
        rate = self.n_readings * 1000.0 / self.STATUS_INTERVAL_MS
        dropped = self.n_dropped
        self.n_readings = 0
        self.n_dropped = 0

        text = f"{rate:.1f} readings/s"
        if dropped:
            text += f"  ·  {dropped} dropped"
            self.status_label.setStyleSheet("color: #FFB555;")
        else:
            self.status_label.setStyleSheet("color: #888888;")
        self.status_label.setText(text)

    def closeEvent(self, event):
        """Shut the worker thread down cleanly."""
        self.redraw_timer.stop()
        self.label_timer.stop()
        self.status_timer.stop()
        # Run stop() on the worker thread and wait for it, so the polling
        # timer is torn down by the thread that owns it.
        QMetaObject.invokeMethod(self.worker, "stop", Qt.BlockingQueuedConnection)
        self.thread.quit()
        self.thread.wait(2000)
        super().closeEvent(event)


def main():
    """Main entry point for the GUI application."""
    # Configure logging
    logging.basicConfig(
        level=logging.CRITICAL + 1,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    logger.info("Starting Optokon PM-4212 Live Monitor")

    app = QApplication(sys.argv)
    window = PowerMeterGUI()
    window.show()

    logger.info("GUI window displayed")
    exit_code = app.exec_()

    logger.info(f"Application exiting with code {exit_code}")
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
