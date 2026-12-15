# Development log: real problems and how they were solved

- **Server tests, agent showed OFFLINE.** A test called `enroll_agent(...)` without keeping the result, so
  Python freed the agent's socket right away and the server correctly marked the computer offline. The
  fix was in the test (keep the connection open), and it confirmed that disconnect handling works.
- **Sampling without administrator rights on macOS.** `psutil.net_connections()` raises AccessDenied for a
  normal user, so the sampler falls back to asking each process for its own connections. The first version
  crashed there: a process's own connection list has no `pid` field (`_replace(pid=...)` raised TypeError).
  The fix keeps the pid next to each connection as a pair. Found by the sampler test on a Mac.
- **Notifying the employee from a worker thread.** Control commands run in a worker thread so a slow kill
  does not block the event loop, but the notice to the UI is a coroutine of the event loop. The first version
  called `asyncio.ensure_future` from the worker thread and crashed ("no current event loop"). The fix hands
  the coroutine back with `asyncio.run_coroutine_threadsafe`. Found by the end-to-end test.
