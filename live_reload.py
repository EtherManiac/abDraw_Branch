"""Debounced project monitoring. Worker results contain data only, never Tk objects."""

from concurrent.futures import ThreadPoolExecutor

from abdraw import Project
from project_io import file_signature


def probe_project(path, ignored, candidate):
    """Read and validate only after the same changed signature is seen twice."""
    try:
        signature = file_signature(path)
    except OSError:
        return None, None
    if signature in ignored or signature != candidate:
        return signature, None
    try:
        project = Project.load(path)
        if project.signature == signature and not project.validate():
            return signature, project.to_dict()
    except Exception:
        # A writer may still be replacing the file or writing its contents.
        pass
    return None, None


class LiveReload:
    interval = 350

    def __init__(self, manager):
        self.manager = manager
        self.root = manager.app.root
        self.enabled = False
        self.suspended = False
        self.candidate = None
        self.pending = None
        self.failed = None
        self.future = None
        self.executor = None
        self.timer = None
        self.generation = 0
        self.root.bind("<Destroy>", self._close, add="+")

    def _close(self, event):
        if event.widget is self.root:
            if self.timer is not None:
                self.root.after_cancel(self.timer)
            if self.executor is not None:
                self.executor.shutdown(wait=False)

    def reset(self):
        self.generation += 1
        self.suspended = False
        self.candidate = self.pending = self.failed = None
        self._schedule()

    def set_enabled(self, enabled):
        self.enabled = enabled
        self.generation += 1
        self.candidate = self.pending = None
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        self._schedule()

    def _schedule(self):
        if (self.enabled and not self.suspended and self.manager.current_file
                and self.timer is None):
            self.timer = self.root.after(self.interval, self._tick)

    def _tick(self):
        self.timer = None
        if not self.enabled or self.suspended or not self.manager.current_file:
            return
        if self.future is not None and not self.future.done():
            self._schedule()
            return
        if self.future is not None:
            signature, data = self.future.result()
            self.future = None
            if self.request_generation == self.generation:
                self.candidate = signature
                if data is not None:
                    self.pending = signature, data
                elif self.pending is not None and signature != self.pending[0]:
                    self.pending = None
        if self.pending is not None and not self.manager.reload_busy():
            signature, data = self.pending
            self.pending = None
            self.suspended = True  # Allow modal conflict dialogs to run their own event loop.
            outcome = self.manager.accept_external(signature, data)
            if outcome == "keep":
                return
            self.suspended = False
            if outcome == "failed":
                self.failed = signature
        if self.executor is None:
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="abdraw-reload")
        ignored = {self.manager.signature, self.failed}
        if self.pending is not None:
            ignored.add(self.pending[0])
        self.request_generation = self.generation
        self.future = self.executor.submit(probe_project, self.manager.current_file, ignored, self.candidate)
        self._schedule()
