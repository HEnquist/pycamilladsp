"""
Tests of the library against a running CamillaDSP.

The binary is found through the `CAMILLADSP_BIN` environment variable,
and the tests that need it are skipped when it is not set.

CamillaDSP runs with `Stdin` capture and `File` playback to `/dev/null`.
Neither device waits for a clock, so a free-running source such as `/dev/zero`
would make CamillaDSP process as fast as it can and keep a CPU core fully loaded.
Instead a thread writes silence to stdin at the sample rate, one chunk at a time,
which paces the whole pipeline like a real capture device would.
"""

import os
import socket
import subprocess
import threading
import time
from contextlib import contextmanager

import pytest
import yaml

from camilladsp import (
    CamillaClient,
    ConfigValidationError,
    InvalidRequestError,
    ProcessingNotRunningError,
    ProcessingState,
    ProcessingStoppedError,
    StopReason,
)

SAMPLERATE = 44100
CHUNKSIZE = 1024
CHANNELS = 2
# S16_LE
BYTES_PER_FRAME = 2 * CHANNELS

CONFIG = {
    "title": "Integration test",
    "devices": {
        "samplerate": SAMPLERATE,
        "chunksize": CHUNKSIZE,
        "capture": {"type": "Stdin", "channels": CHANNELS, "format": "S16_LE"},
        "playback": {
            "type": "File",
            "channels": CHANNELS,
            "format": "S16_LE",
            "filename": "/dev/null",
        },
    },
    "pipeline": [],
}

SPECTRUM = {"side": "capture", "min_freq": 20.0, "max_freq": 20000.0, "n_bins": 10}

# How long to wait for CamillaDSP to start, to change state, or to send events.
TIMEOUT = 10.0


def free_port():
    """Get a port that nothing listens on."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def feed_silence(stdin, stop):
    """Write one chunk of silence per chunk duration until `stop` is set."""
    silence = bytes(CHUNKSIZE * BYTES_PER_FRAME)
    period = CHUNKSIZE / SAMPLERATE
    deadline = time.monotonic()
    try:
        while not stop.is_set():
            stdin.write(silence)
            stdin.flush()
            deadline += period
            stop.wait(max(0.0, deadline - time.monotonic()))
    except BrokenPipeError:
        pass


def wait_for(getter, expected):
    """Poll `getter` until it returns `expected`."""
    deadline = time.monotonic() + TIMEOUT
    value = getter()
    while value != expected:
        assert time.monotonic() < deadline, f"got {value!r}, expected {expected!r}"
        time.sleep(0.05)
        value = getter()


def start_thread(target):
    """Run a blocking call in a thread, and collect what it raises."""
    errors = []

    def run():
        try:
            target()
        except Exception as err:  # pylint: disable=broad-exception-caught
            errors.append(err)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, errors


class Server:
    """A running CamillaDSP process, and a client connected to it."""

    def __init__(self, process, port):
        self.process = process
        self.port = port
        self.client = CamillaClient("127.0.0.1", port)

    def connect(self):
        """Connect the client, retrying until the websocket server is up."""
        deadline = time.monotonic() + TIMEOUT
        while True:
            try:
                self.client.connect()
                return
            except ConnectionRefusedError:
                assert self.process.poll() is None, "CamillaDSP exited during startup"
                assert time.monotonic() < deadline, "CamillaDSP did not start"
                time.sleep(0.05)

    def new_client(self):
        """Connect a second client, for a subscription that blocks the first one."""
        client = CamillaClient("127.0.0.1", self.port)
        client.connect()
        return client


@contextmanager
def run_cdsp(tmp_path, wait):
    """
    Start CamillaDSP, with the config file, or in wait mode without a config.
    Without wait mode, CamillaDSP exits when processing stops.
    """
    binary = os.environ.get("CAMILLADSP_BIN")
    if not binary:
        pytest.skip("CAMILLADSP_BIN is not set")
    port = free_port()
    args = [binary, "-p", str(port)]
    if wait:
        args.append("-w")
    else:
        config_path = tmp_path / "config.yml"
        config_path.write_text(yaml.dump(CONFIG))
        args.append(str(config_path))
    process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    stop = threading.Event()
    feeder = threading.Thread(target=feed_silence, args=(process.stdin, stop))
    feeder.start()
    server = Server(process, port)
    try:
        server.connect()
        yield server
    finally:
        server.client.disconnect()
        stop.set()
        # While processing is stopped nothing reads stdin, so the feeder can be
        # blocked in a write. Ending the process first gets it out of there.
        process.terminate()
        try:
            process.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        feeder.join()
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass


@pytest.fixture
def cdsp(tmp_path):
    """Start CamillaDSP, and wait until it is processing."""
    with run_cdsp(tmp_path, wait=False) as server:
        wait_for(server.client.general.state, ProcessingState.RUNNING)
        yield server


@pytest.fixture
def cdsp_waiting(tmp_path):
    """Start CamillaDSP in wait mode, where it waits for a config."""
    with run_cdsp(tmp_path, wait=True) as server:
        yield server


def test_connect(cdsp):
    assert cdsp.client.is_connected()
    assert cdsp.client.versions.camilladsp()


def test_getters_and_setters(cdsp):
    client = cdsp.client
    assert client.config.title() == CONFIG["title"]
    assert client.config.active()["devices"]["capture"]["type"] == "Stdin"
    assert client.config.get_value("/devices/samplerate") == SAMPLERATE
    assert len(client.levels.capture_rms()) == CHANNELS
    client.volume.set_main_volume(-12.5)
    assert client.volume.main_volume() == -12.5
    client.volume.set_main_mute(True)
    assert client.volume.main_mute() is True


def test_set_valid_config(cdsp):
    cdsp.client.config.set_active({**CONFIG, "title": "Changed"})
    wait_for(cdsp.client.config.title, "Changed")
    assert cdsp.client.general.state() == ProcessingState.RUNNING


def test_set_invalid_config(cdsp):
    step = {"type": "Filter", "channels": [0], "names": ["nosuchfilter"]}
    invalid = {**CONFIG, "title": "Rejected", "pipeline": [step]}
    with pytest.raises(ConfigValidationError) as err:
        cdsp.client.config.set_active(invalid)
    assert "nosuchfilter" in str(err.value)
    assert cdsp.client.config.title() == CONFIG["title"]
    assert cdsp.client.general.state() == ProcessingState.RUNNING


def test_subscription(cdsp):
    events = []

    def callback(event):
        events.append(event)
        return len(events) < 3

    thread, errors = start_thread(
        lambda: cdsp.client.levels.subscribe_signal_levels(callback, side="capture")
    )
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the subscription did not end"
    assert not errors
    assert len(events) == 3
    assert all(event["side"] == "capture" for event in events)
    assert all(len(event["rms"]) == CHANNELS for event in events)
    # The subscription is stopped, so the connection accepts commands again.
    assert cdsp.client.general.state() == ProcessingState.RUNNING


def test_stop_subscription_with_events_in_flight(cdsp):
    """
    The events for the two sides are sent together, so stopping on the first one
    leaves the other one on its way, ahead of the reply to `StopSubscription`.
    """
    for _ in range(20):
        thread, errors = start_thread(
            lambda: cdsp.client.levels.subscribe_signal_levels(lambda _event: False)
        )
        thread.join(TIMEOUT)
        assert not thread.is_alive(), "the subscription did not end"
        assert not errors
        assert cdsp.client.is_connected()


def test_get_spectrum(cdsp):
    # CamillaDSP starts collecting audio for the spectrum at the first request,
    # so the requests fail until it has enough.
    deadline = time.monotonic() + TIMEOUT
    while True:
        try:
            spectrum = cdsp.client.spectrum.get_spectrum(**SPECTRUM)
            break
        except InvalidRequestError:
            assert time.monotonic() < deadline, "the spectrum never got enough data"
            time.sleep(0.1)
    assert len(spectrum["frequencies"]) == SPECTRUM["n_bins"]
    assert len(spectrum["magnitudes"]) == SPECTRUM["n_bins"]


@pytest.mark.xfail(
    strict=True,
    reason="CamillaDSP still treats the subscription as active right after the final event, "
    "https://github.com/HEnquist/camilladsp/issues/599",
)
def test_spectrum_subscription_ends_when_processing_stops(cdsp_waiting):
    client = cdsp_waiting.client
    with pytest.raises(ProcessingNotRunningError):
        client.spectrum.subscribe_spectrum(lambda _event: False, **SPECTRUM)
    client.config.set_active(CONFIG)
    wait_for(client.general.state, ProcessingState.RUNNING)

    watcher = cdsp_waiting.new_client()
    subscribed = threading.Event()

    def callback(_event):
        subscribed.set()
        return True

    thread, errors = start_thread(
        lambda: watcher.spectrum.subscribe_spectrum(callback, **SPECTRUM)
    )
    assert subscribed.wait(TIMEOUT), "no events arrived"
    client.general.stop()
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the subscription did not end"
    assert len(errors) == 1 and isinstance(errors[0], ProcessingStoppedError)
    # CamillaDSP ended the subscription itself, so the connection accepts commands again.
    assert watcher.general.state() == ProcessingState.INACTIVE
    watcher.disconnect()


def test_state_changes(cdsp_waiting):
    client = cdsp_waiting.client
    assert client.general.state() == ProcessingState.INACTIVE

    watcher = cdsp_waiting.new_client()
    events = []

    def callback(event):
        events.append(event)
        return event["state"] != "Inactive"

    thread, errors = start_thread(lambda: watcher.general.subscribe_state(callback))
    # There is no event for the current state, so nothing shows when the subscription
    # is in place. Give CamillaDSP time to handle the command before changing state.
    time.sleep(0.5)
    client.config.set_active(CONFIG)
    wait_for(client.general.state, ProcessingState.RUNNING)
    client.general.stop()
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the subscription did not end"
    assert not errors
    # A quick transition can be left out, so Starting is not always there.
    states = [event["state"] for event in events]
    assert "Running" in states
    assert states[-1] == "Inactive"
    assert "stop_reason" in events[-1]
    assert client.general.stop_reason() == StopReason.NONE
    watcher.disconnect()


def test_server_goes_away_during_subscription(cdsp):
    subscribed = threading.Event()

    def callback(_event):
        subscribed.set()
        return True

    thread, errors = start_thread(
        lambda: cdsp.client.levels.subscribe_signal_levels(callback)
    )
    assert subscribed.wait(TIMEOUT), "no events arrived"
    cdsp.process.kill()
    thread.join(TIMEOUT)
    assert not thread.is_alive(), "the subscription did not end"
    assert len(errors) == 1 and isinstance(errors[0], IOError)
    assert not cdsp.client.is_connected()


def test_disconnect_and_reconnect(cdsp):
    client = cdsp.client
    client.disconnect()
    assert not client.is_connected()
    with pytest.raises(IOError):
        client.general.state()
    client.connect()
    assert client.general.state() == ProcessingState.RUNNING


def test_refused_connection():
    client = CamillaClient("127.0.0.1", free_port())
    with pytest.raises(ConnectionRefusedError):
        client.connect()
    assert not client.is_connected()
