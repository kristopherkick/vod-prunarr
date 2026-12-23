"""Progress, ETA, a log file and the Status message for long runs."""
import json
import os
import time

SAVE_EVERY = 5      # seconds between progress file and UI updates
LOG_EVERY = 30      # seconds between progress lines in the log
LOG_LIMIT = 5 * 1024 * 1024
STATE_FILE = "progress.json"


def duration(seconds):
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{seconds // 60} min"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


class TeeLogger:
    """Write to the Dispatcharr logger and to a plain log file the user can open."""

    def __init__(self, logger, path):
        self.logger, self.path = logger, path
        try:
            if path and os.path.getsize(path) > LOG_LIMIT:
                os.replace(path, path + ".1")
        except OSError:
            pass

    def _write(self, level, message, args):
        getattr(self.logger, level)(message, *args)
        if not self.path:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {level.upper()} {message % args if args else message}\n")
        except (OSError, TypeError, ValueError):
            pass

    def info(self, message, *args):
        self._write("info", message, args)

    def warning(self, message, *args):
        self._write("warning", message, args)

    def error(self, message, *args):
        self._write("error", message, args)


class Progress:
    """A run is a series of phases, each covering part of the 0-100 bar."""

    def __init__(self, data_dir, action, report, log, guard=lambda: None):
        self.path = os.path.join(data_dir, STATE_FILE)
        self.report, self.log = report, log
        self.guard, self._guarded = guard, 0  # guard raises if the run must stop
        self.state = {"action": action, "started": time.time(), "finished": None, "phase": "Starting",
                      "percent": 0, "done": 0, "total": None, "result": None, "timings": []}
        self._span = (0, 0)
        self._phase_start = self.state["started"]
        self._saved = self._logged = 0
        self._save()

    def phase(self, low, high, label, total=None):
        self.guard()
        self._close_phase()
        self._span = (low, high)
        self._phase_start = self._logged = time.time()
        self.state.update(phase=label, percent=low, done=0, total=total)
        self.log.info("%s%s", label, f" ({total:,} to do)" if total else "")
        self.report(low, label)
        self._save()

    def step(self, done, total=None):
        state = self.state
        state["done"], state["total"] = done, total or state["total"]
        low, high = self._span
        if state["total"]:
            state["percent"] = int(low + (high - low) * min(done / state["total"], 1))
        now = time.time()
        if now - self._guarded >= 1:
            self._guarded = now
            self.guard()
        if now - self._saved >= SAVE_EVERY:
            self.report(state["percent"], describe(state, now))
            self._save()
        if now - self._logged >= LOG_EVERY:
            self._logged = now
            self.log.info("%s", describe(state, now))

    def finish(self, result):
        self._close_phase()
        self.state.update(finished=time.time(), phase="Finished", result=result)
        self.log.info("Finished in %s. %s", duration(self.state["finished"] - self.state["started"]), result)
        if self.state["timings"]:
            self.log.info("Time per step: %s", "; ".join(f"{n} {duration(s)}" for n, s in self.state["timings"]))
        self._save()

    def _close_phase(self):
        if self.state["phase"] not in ("Starting", "Finished"):
            self.state["timings"].append((self.state["phase"], round(time.time() - self._phase_start)))

    def _save(self):
        self._saved = time.time()
        self.state["updated"] = self._saved
        self.state["phase_started"] = self._phase_start
        try:
            with open(self.path + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(self.state, fh)
            os.replace(self.path + ".tmp", self.path)
        except OSError:
            pass


def describe(state, now=None):
    """One line: phase, count, rate and time left for the current step."""
    now = now or time.time()
    text = state["phase"]
    done, total = state.get("done"), state.get("total")
    spent = now - state.get("phase_started", now)
    if done:
        text += f": {done:,}" + (f" of {total:,} ({100 * done // total}%)" if total else "")
        if spent >= 5:
            rate = done / spent
            text += f", {rate:,.0f}/s"
            if total and total > done:
                text += f", about {duration((total - done) / rate)} left in this step"
    return text


def status_text(data_dir, running):
    try:
        with open(os.path.join(data_dir, STATE_FILE), encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError):
        return "A run is in progress." if running else "No run recorded yet."
    name = state["action"].capitalize()
    now = time.time()
    if running:
        return (f"{name} is running ({duration(now - state['started'])} so far). "
                f"{describe(state, now)}.")
    ago = duration(now - (state.get("finished") or state.get("updated") or now))
    if not state.get("finished"):
        return f"The last {name} stopped {ago} ago during '{state['phase']}' without finishing."
    steps = "; ".join(f"{n} {duration(s)}" for n, s in state.get("timings", []))
    return (f"Last run: {name}, {ago} ago, took {duration(state['finished'] - state['started'])}. "
            f"{state['result']} Steps: {steps}")
