"""Role names and model inheritance shared by model resolution and the harness."""

ANALYST, PLANNER, SUPERVISOR, OPTIMIZER = "analyst", "planner", "supervisor", "optimizer"
CHAT_ROLES = (ANALYST, PLANNER, SUPERVISOR)
REVIEWER = "reviewer"
ALL_ROLES = (*CHAT_ROLES, OPTIMIZER, REVIEWER)
EXTRA_ROLES = ("scout", REVIEWER, "looker")
IMPLEMENTED_EXTRA_ROLES = (REVIEWER,)
INHERITS = {OPTIMIZER: PLANNER, REVIEWER: PLANNER}
