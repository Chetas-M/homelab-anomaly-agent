import os
import time
import signal
import logging
import platform
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv
import psutil
import requests

from collector.buffer import DEFAULT_MAX_SPOOL_BYTES, TelemetrySpoolBuffer

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Load project's .env file located at the project root
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = PROJECT_ROOT / ".env"
load_dotenv(dotenv_path=ENV_PATH, override=False)

NODE_ID = os.getenv("NODE_ID", "default-node")
INGEST_URL = os.getenv("INGEST_URL", "http://localhost:8002/ingest")
INGEST_TOKEN = (os.getenv("INGEST_TOKEN") or os.getenv("NODE_TOKEN") or "").strip()
COLLECT_INTERVAL = int(os.getenv("COLLECT_INTERVAL", "30"))
HAS_GPU = os.getenv("HAS_GPU", "false").lower() == "true"
SPOOL_DB_PATH = os.getenv("SPOOL_DB_PATH", str(PROJECT_ROOT / "data" / "collector_spool.db"))
SPOOL_MAX_BYTES = int(os.getenv("SPOOL_MAX_BYTES", str(DEFAULT_MAX_SPOOL_BYTES)))
SPOOL_DRAIN_BATCH_SIZE = max(1, int(os.getenv("SPOOL_DRAIN_BATCH_SIZE", "50")))
SPOOL_MAX_BACKOFF_SECONDS = max(COLLECT_INTERVAL, int(os.getenv("SPOOL_MAX_BACKOFF_SECONDS", "300")))

pynvml = None
if HAS_GPU:
    try:
        import pynvml
        pynvml.nvmlInit()
        GPU_AVAILABLE = True
    except ImportError:
        logger.warning("pynvml not installed, GPU metrics will be unavailable")
        GPU_AVAILABLE = False
    except Exception as e:
        logger.warning(f"NVML initialization failed ({e}), GPU metrics will be unavailable")
        GPU_AVAILABLE = False
else:
    GPU_AVAILABLE = False

class Collector:
    def __init__(
        self,
        spool_path: Optional[str | Path] = None,
        max_spool_bytes: Optional[int] = None,
        ingest_token: Optional[str] = None,
    ):
        self.last_net_io = psutil.net_io_counters()
        self.last_disk_io = psutil.disk_io_counters()
        self.last_time = time.monotonic()
        self.session = requests.Session()
        self.ingest_token = INGEST_TOKEN if ingest_token is None else ingest_token
        self.spool_path = Path(spool_path) if spool_path is not None else Path(SPOOL_DB_PATH)
        self.max_spool_bytes = SPOOL_MAX_BYTES if max_spool_bytes is None else max_spool_bytes
        self._buffer: Optional[TelemetrySpoolBuffer] = None
        self.consecutive_failures = 0
        self._shutdown = False
        
        # Prime the CPU percentage calculation
        psutil.cpu_percent(interval=None)

        # Cache GPU handle if GPU collection is available
        self.gpu_handle = None
        if GPU_AVAILABLE:
            try:
                self.gpu_handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            except Exception as e:
                logger.warning(f"Failed to acquire GPU handle at index 0: {e}")
                self.gpu_handle = None

    @property
    def buffer(self) -> TelemetrySpoolBuffer:
        if self._buffer is None:
            self._buffer = TelemetrySpoolBuffer(self.spool_path, max_bytes=self.max_spool_bytes)
        return self._buffer

    def collect_metrics(self):
        now_time = time.monotonic()
        elapsed = now_time - self.last_time
        
        # CPU
        cpu_pct = psutil.cpu_percent(interval=None)
        
        # Memory
        mem = psutil.virtual_memory()
        mem_pct = mem.percent
        
        # Swap
        swap = psutil.swap_memory()
        swap_pct = swap.percent
        
        # Disk IO
        disk_io = psutil.disk_io_counters()
        disk_read_bps = None
        disk_write_bps = None
        if disk_io and self.last_disk_io and elapsed > 0:
            delta_read = disk_io.read_bytes - self.last_disk_io.read_bytes
            delta_write = disk_io.write_bytes - self.last_disk_io.write_bytes
            disk_read_bps = (delta_read / elapsed) if delta_read >= 0 else None
            disk_write_bps = (delta_write / elapsed) if delta_write >= 0 else None
            
        # Disk Usage (using root/C: drive depending on OS)
        try:
            path = "C:\\" if platform.system() == "Windows" else "/"
            disk_usage = psutil.disk_usage(path)
            disk_used_pct = disk_usage.percent
        except Exception as e:
            logger.debug(f"Could not get disk usage: {e}")
            disk_used_pct = None
            
        # Network IO
        net_io = psutil.net_io_counters()
        net_in_bps = None
        net_out_bps = None
        if net_io and self.last_net_io and elapsed > 0:
            delta_recv = net_io.bytes_recv - self.last_net_io.bytes_recv
            delta_sent = net_io.bytes_sent - self.last_net_io.bytes_sent
            net_in_bps = (delta_recv / elapsed) if delta_recv >= 0 else None
            net_out_bps = (delta_sent / elapsed) if delta_sent >= 0 else None
            
        # Load averages (Not supported natively on Windows via psutil in the same way)
        load1, load5, load15 = None, None, None
        if hasattr(psutil, "getloadavg"):
            try:
                load1, load5, load15 = psutil.getloadavg()
            except Exception:
                pass
                
        # Temperature
        temp_c = None
        if hasattr(psutil, "sensors_temperatures"):
            try:
                temps = psutil.sensors_temperatures()
                if temps:
                    # Just grab the first coretemp if available, otherwise just grab the first available
                    first_sensor = list(temps.values())[0]
                    if first_sensor:
                        temp_c = first_sensor[0].current
            except Exception:
                pass
                
        # GPU Metrics
        gpu_util_pct = None
        gpu_vram_pct = None
        if GPU_AVAILABLE and self.gpu_handle is not None:
            try:
                util = pynvml.nvmlDeviceGetUtilizationRates(self.gpu_handle)
                gpu_util_pct = float(util.gpu)
                
                mem_info = pynvml.nvmlDeviceGetMemoryInfo(self.gpu_handle)
                gpu_vram_pct = (mem_info.used / mem_info.total) * 100.0
            except Exception as e:
                logger.debug(f"Failed to collect GPU metrics: {e}")
                
        # Update last counters
        self.last_net_io = net_io
        self.last_disk_io = disk_io
        self.last_time = now_time
        
        return {
            "node_id": NODE_ID,
            "ts": datetime.now(timezone.utc).isoformat(),
            "cpu_pct": cpu_pct,
            "mem_pct": mem_pct,
            "swap_pct": swap_pct,
            "disk_read_bps": disk_read_bps,
            "disk_write_bps": disk_write_bps,
            "disk_used_pct": disk_used_pct,
            "net_in_bps": net_in_bps,
            "net_out_bps": net_out_bps,
            "load1": load1,
            "load5": load5,
            "load15": load15,
            "temp_c": temp_c,
            "gpu_util_pct": gpu_util_pct,
            "gpu_vram_pct": gpu_vram_pct
        }

    def _build_headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.ingest_token:
            headers["X-Node-Token"] = self.ingest_token
        return headers

    def _send_payload(self, payload: Dict[str, Any]) -> str:
        """
        Send a single telemetry payload to INGEST_URL.
        Returns:
          'ok' - delivered or deduplicated (2xx)
          'drop' - unrecoverable 4xx payload schema error (400/422)
          'retry' - transient network/server/auth error; keep/spool for retry
        """
        try:
            response = self.session.post(
                INGEST_URL,
                json=payload,
                headers=self._build_headers(),
                timeout=5,
            )
            if 200 <= response.status_code < 300:
                return "ok"
            if response.status_code in (400, 422):
                logger.error(
                    "Dropping rejected payload (HTTP %s): %s",
                    response.status_code,
                    response.text[:200],
                )
                return "drop"
            logger.warning("Ingestion failed with HTTP %s", response.status_code)
            return "retry"
        except requests.RequestException as exc:
            logger.error("Failed to send metrics: %s", exc)
            return "retry"

    def flush_spool(self, batch_limit: int = SPOOL_DRAIN_BATCH_SIZE) -> int:
        """
        Drain buffered samples in chronological order.
        Returns the number of buffered samples successfully sent or dropped.
        Stops immediately on transient connectivity failure to preserve order.
        """
        drained = 0
        pending = self.buffer.peek_batch(limit=batch_limit)
        for row_id, payload in pending:
            outcome = self._send_payload(payload)
            if outcome in ("ok", "drop"):
                self.buffer.mark_sent([row_id])
                drained += 1
            else:
                self.buffer.mark_failed(row_id)
                break
        return drained

    def compute_backoff_seconds(self) -> float:
        if self.consecutive_failures <= 0:
            return float(COLLECT_INTERVAL)
        backoff = min(
            float(SPOOL_MAX_BACKOFF_SECONDS),
            float(COLLECT_INTERVAL) * (2 ** min(self.consecutive_failures - 1, 6)),
        )
        return backoff

    def process_once(self) -> bool:
        """
        Collect one sample and attempt delivery (draining any spooled backlog first).
        Returns True if the central API is reachable and sample was delivered.
        """
        metrics = self.collect_metrics()

        # Always drain backlog chronologically before sending the newest sample
        if self.buffer.count() > 0:
            self.flush_spool()
            # If backlog still remains, spool the newest sample to preserve chronological order
            if self.buffer.count() > 0:
                self.buffer.enqueue(metrics)
                self.consecutive_failures += 1
                return False

        outcome = self._send_payload(metrics)
        if outcome == "ok":
            self.consecutive_failures = 0
            return True
        if outcome == "drop":
            return True

        # Transient failure: spool locally for later replay
        self.buffer.enqueue(metrics)
        self.consecutive_failures += 1
        return False

    def run(self):
        logger.info(f"Starting collector for node '{NODE_ID}'")
        logger.info(f"Ingest URL: {INGEST_URL}")
        logger.info(f"Interval: {COLLECT_INTERVAL}s | Spool: {self.spool_path}")

        def _handle_signal(signum, _frame):
            logger.info("Received signal %s, stopping collector gracefully...", signum)
            self._shutdown = True

        try:
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)
        except ValueError:
            # signal.signal only works in main thread
            pass

        # Give initial interval to prime rates accurately
        time.sleep(1)

        while not self._shutdown:
            try:
                ok = self.process_once()
                if ok:
                    logger.debug("Metrics ingested successfully")
            except Exception as e:
                logger.error(f"Unexpected error during collection: {e}")
                self.consecutive_failures += 1

            sleep_seconds = self.compute_backoff_seconds() if self.consecutive_failures > 0 else float(COLLECT_INTERVAL)
            time.sleep(sleep_seconds)

    def close(self):
        if hasattr(self, "session") and self.session:
            self.session.close()

if __name__ == "__main__":
    collector = Collector()
    try:
        collector.run()
    finally:
        collector.close()
