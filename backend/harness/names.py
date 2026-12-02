"""Role names and model inheritance shared by model resolution and the harness."""

ANALYST, PLANNER, SUPERVISOR, OPTIMIZER = "analyst", "planner", "supervisor", "optimizer"
CHAT_ROLES = (ANALYST, PLANNER, SUPERVISOR)
REVIEWER = "reviewer"
SCOUT = "scout"
ALL_ROLES = (*CHAT_ROLES, OPTIMIZER, REVIEWER, SCOUT)
EXTRA_ROLES = (SCOUT, REVIEWER, "looker")
IMPLEMENTED_EXTRA_ROLES = (REVIEWER, SCOUT)
INHERITS = {OPTIMIZER: PLANNER, REVIEWER: PLANNER, SCOUT: ANALYST}
