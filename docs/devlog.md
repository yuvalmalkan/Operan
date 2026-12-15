# Development log: real problems and how they were solved

- **Server tests, agent showed OFFLINE.** A test called `enroll_agent(...)` without keeping the result, so
  Python freed the agent's socket right away and the server correctly marked the computer offline. The
  fix was in the test (keep the connection open), and it confirmed that disconnect handling works.
