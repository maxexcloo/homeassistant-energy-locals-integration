# AGENTS.md

- Read Energy Locals interval timestamps as `Australia/Sydney` local time,
  including daylight saving (the API always returns 48 half-hours per day).
- Keep missing usage or cost data as `None`; never substitute zero.
- Never clear or overwrite existing statistics until complete replacement
  history has been fetched and staged.
- Keep statistic IDs (`energy_locals:account_<id>_usage`,
  `energy_locals:account_<id>_cost`), config entry data keys, and entity unique
  IDs stable unless migrating them.
