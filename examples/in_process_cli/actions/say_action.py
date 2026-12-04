"""Prints through the host's ``out`` service instead of stdout directly."""

from statemachine_engine.actions.base import BaseAction


class SayAction(BaseAction):
    """
    YAML Usage:
        actions:
          - type: say
            params:
              message: "door is {current_state}"
    """

    async def execute(self, context):
        context["services"]["out"](self.config["params"]["message"])
        return None
