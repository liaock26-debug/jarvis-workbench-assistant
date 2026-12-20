"""Translate validated Inventory plans into the Arm API v1 or legacy arm contract."""
from uuid import NAMESPACE_URL, uuid5

from project_a_llm.workbench_layout import TEMPORARY_LOCATIONS


CLEAN_MISS_CODES = ("OBJECT_NOT_FOUND", "ITEM_NOT_IN_AREA", "WRONG_OBJECT_IN_SLOT", "GRASP_REFUSED")


def clean_miss(report):
    """The arm looked, moved nothing and is free again, so other items may still be carried."""
    error = report.get("error") if isinstance(report, dict) else None
    return (isinstance(error, dict) and error.get("code") in CLEAN_MISS_CODES and error.get("arm_safe") is True
            and not error.get("holding") and not report.get("held_object")
            and report.get("database_location") != "GRIPPER")


def only_clean_misses(receipt):
    """True when every failed arm report of this action receipt is a clean miss."""
    if not isinstance(receipt, dict) or receipt.get("error"):
        return False
    failed = [r for r in receipt.get("receipts") or [] if r.get("execution") != "completed"]
    return bool(failed) and all(clean_miss(r) for r in failed)


def finish_action(args, actor, turn_id, data, publish, emit, arm_execute=None):
    action = args["action"]
    if "clarification" in data:
        return {**data, "execution": "clarify"}
    if action in ("move", "set_home"):
        receipt = {**data, "execution": "updated", "physical_completion": False}
    elif data.get("simulated"):
        receipt = {**data, "execution": "simulated", "physical_completion": False}
    elif data.get("arm_backend") in ("v1_sim", "v1"):
        if arm_execute is None:
            raise RuntimeError("尚未連接 v1 手臂執行器")
        store_req = data.get("store_request")
        if store_req is not None:
            exec_res = arm_execute(data["tasks"], actor, turn_id, emit, store_request=store_req)
        else:
            exec_res = arm_execute(data["tasks"], actor, turn_id, emit)
        receipt = {**data, **exec_res}
    else:
        commands = []
        for task in data["tasks"]:
            task_id = str(
                uuid5(
                    NAMESPACE_URL,
                    f"project_a/{action}/{turn_id}/{task['object_id']}/{task['target_location']}",
                )
            )
            command = dict(
                utterance_id=turn_id,
                task_id=task_id,
                user_id=actor,
                api=(
                    "place_object"
                    if action in ("pick", "place") and task["target_location"] in TEMPORARY_LOCATIONS
                    else "return_object"
                ),
                args=task,
            )
            publish(command)
            emit("arm_dispatch", api="/project_a/arm/command", command=command)
            commands.append(command)
        receipt = {
            **data,
            "execution": "dispatched" if commands else "noop",
            "commands": commands,
            "physical_completion": False,
        }
    emit("action_result", action=action, result=receipt)
    return receipt
