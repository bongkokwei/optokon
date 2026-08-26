"""
Optokon PM-4212 Live Monitor GUI

A PyQt5-based graphical interface for real-time monitoring of optical power
from an Optokon PM-4212 power meter with 4-channel display and live plotting.

Serial I/O runs on a dedicated worker thread so that the Qt event loop is
never blocked waiting on the instrument. Only the most recent reading is
displayed, so the GUI stays in step with the meter even if the instrument
occasionally replies more slowly than the polling interval.
"""

import sys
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
    """

    connected = pyqtSignal(str)  # device info
    connection_failed = pyqtSignal(str)  # error message
    disconnected = pyqtSignal()
    reading = pyqtSignal(list)  # power values in dBm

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
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.timeout.connect(self._poll)
        self._timer.start(self.interval_ms)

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
        """Perform one read/parse cycle and publish the result."""
        if self.meter is None:
            return
        try:
            readings = self.meter.read_power()
        except Exception as e:
            logger.error(f"Error reading power: {e}")
            return

        if readings and len(readings) >= OptokonPM4212.NUM_CHANNELS:
            self.reading.emit(list(readings))
        else:
            logger.warning(f"Invalid reading: {readings}")


class PowerMeterGUI(QWidget):
    """
    Live monitoring GUI for Optokon PM-4212 optical power meter.

    Features:
    - Real-time power display for 4 channels
    - Live waveform plotting with scrolling history
    - Configurable serial port and update interval
    - Colour-coded display for each channel
    """

    # Display parameters
    MAX_HISTORY_POINTS = 100
    DEFAULT_PORT = "COM10"
    UPDATE_INTERVAL_MS = 100  # Instrument polling interval in milliseconds
    REDRAW_INTERVAL_MS = 50  # Screen refresh interval in milliseconds
    NOISE_FLOOR = -80.0  # dBm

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

        # Data storage for the chart (scrolling history)
        self.data_history = [np.zeros(self.MAX_HISTORY_POINTS) for _ in range(4)]
        self.latest = None  # Most recent reading, consumed by the redraw timer
        self.is_connected = False

        self.initUI()

        # Worker thread performing all serial I/O
        self.thread = QThread(self)
        self.worker = PowerMeterWorker(self.UPDATE_INTERVAL_MS)
        self.worker.moveToThread(self.thread)
        self.request_start.connect(self.worker.start)
        self.request_stop.connect(self.worker.stop)
        self.worker.reading.connect(self.on_reading)
        self.worker.connected.connect(self.on_connected)
        self.worker.connection_failed.connect(self.on_connection_failed)
        self.worker.disconnected.connect(self.on_disconnected)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.start()

        # Redraw timer: repaints from the newest reading only, so a slow
        # instrument can never leave a backlog of stale frames to catch up on.
        self.redraw_timer = QTimer(self)
        self.redraw_timer.timeout.connect(self.refresh_display)
        self.redraw_timer.start(self.REDRAW_INTERVAL_MS)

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

        left_panel.addStretch()
        main_layout.addLayout(left_panel, 1)

        # --- RIGHT PANEL: Live Waveform Chart ---
        logger.debug("Creating waveform plot")
        self.graphWidget = pg.PlotWidget()
        self.graphWidget.setBackground("k")  # Black background
        self.graphWidget.showGrid(x=True, y=True, alpha=0.3)
        self.graphWidget.setLabel("left", "Power", units="dBm")
        self.graphWidget.setLabel("bottom", "Sample")
        self.graphWidget.setYRange(-60, 10)  # Typical Optokon range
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

    @pyqtSlot()
    def on_disconnected(self):
        """Worker closed the port."""
        self.is_connected = False
        self.latest = None
        self.btn_connect.setText("Connect")
        self.btn_connect.setEnabled(True)
        self.port_input.setEnabled(True)
        self.graphWidget.setTitle("Real-time Power Monitor")

    @pyqtSlot(list)
    def on_reading(self, readings):
        """
        Store the newest reading.

        Older readings that have not been drawn yet are simply overwritten,
        which keeps the display showing the present rather than a backlog.
        """
        self.latest = readings

    def refresh_display(self):
        """Repaint numeric displays and waveform from the newest reading."""
        readings = self.latest
        if readings is None:
            return
        self.latest = None

        for i in range(4):
            val = readings[i]

            # Update text display
            self.channel_labels[i].setText(f"{val:.2f} dBm")

            # Update data buffer (roll values to the left)
            self.data_history[i] = np.roll(self.data_history[i], -1)
            self.data_history[i][-1] = val

            # Update chart curve
            self.curves[i].setData(self.data_history[i])

        logger.debug(f"Updated displays: {readings}")

    def closeEvent(self, event):
        """Shut the worker thread down cleanly."""
        self.redraw_timer.stop()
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
