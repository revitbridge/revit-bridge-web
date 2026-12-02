"""Role names and model inheritance shared by model resolution and the harness."""

ANALYST, PLANNER, SUPERVISOR, OPTIMIZER = "analyst", "planner", "supervisor", "optimizer"
CHAT_ROLES = (ANALYST, PLANNER, SUPERVISOR)
ALL_ROLES = (*CHAT_ROLES, OPTIMIZER)
EXTRA_ROLES = ("scout", "reviewer", "looker")
IMPLEMENTED_EXTRA_ROLES = ()
INHERITS = {OPTIMIZER: PLANNER}
