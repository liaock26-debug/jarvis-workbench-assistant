"""The final chat node's own tool function (ChatNode.query), permission coordinator and SQLite inventory, without ROS
traffic and without an arm: every arm order that would leave the dialogue node is recorded and judged."""
import json, sqlite3, sys, threading
from types import SimpleNamespace
from project_a_llm import chat_core as core
from project_a_llm.chat_node import ChatNode
from project_a_llm.coordinator import Coordinator, MockNotifier
from project_a_llm.inventory import execute, initialize, seed_objects, settle
from project_a_llm.workbench_layout import DEMO_USERS
METHODS = ("query inventory_lookup edit_record inventory_call call_inventory decide_request decide_one execute_granted object_labels recorded "
           "attach_failure direction_settled direction_brief note_direction inventory_brief real_arm").split()

class Rig:
    def __init__(self, start=None, gate=True):
        self.now = 1000.0; self.orders = []; self.writes = []
        db = self.db = sqlite3.connect(":memory:", check_same_thread=False); db.row_factory = sqlite3.Row
        initialize(db); db.executemany("INSERT INTO users VALUES (?,?,?)", DEMO_USERS); seed_objects(db); db.commit()
        for oid, where in (start or {}).items(): db.execute("UPDATE objects SET location=? WHERE object_id=?", (where, oid))
        db.commit(); self.first = self.items()
        n = self.node = SimpleNamespace(delivery_choice={}, arm_offers={}, desk_offers={}, desk_pending={}, lock=threading.RLock(), sessions={})
        n.coordinator = Coordinator(MockNotifier(), clock=lambda: self.now)
        n.coordinator.set_names([dict(user_id=u[0], name=u[1]) for u in DEMO_USERS])
        if not gate: n.coordinator.foreign = lambda *a: []  # control: the permission check switched off
        n.get_parameter = lambda name: SimpleNamespace(value=True)
        n.inventory = SimpleNamespace(wait_for_service=lambda timeout_sec=0: True, call_async=self.serve, remove_pending_request=lambda f: None)
        n.arm = SimpleNamespace(publish=lambda msg: self.orders.append(json.loads(msg.data)))
        n.arm_v1 = SimpleNamespace(snapshot=lambda: dict(simulated=True, online=True, state="IDLE"), execute=self.arm,
                                   execute_control=lambda *a, **k: dict(execution="completed"), look=lambda *a, **k: dict(execution="failed"))
        n.remember_notice = n.announce = n.tell_owner = lambda *a, **k: None
        n.acknowledgement = ChatNode.acknowledgement
        for m in METHODS: setattr(n, m, getattr(ChatNode, m).__get__(n))
    def items(self): return {r["object_id"]: dict(r) for r in self.db.execute("SELECT * FROM objects")}
    def serve(self, req):  # = state_node.handle_request
        ok, out, err = True, "{}", ""
        try:
            with self.db:
                data = execute(self.db, {k: getattr(req, k) for k in ("action", "item", "location", "person")}, req.text, req.user_id)
            if "tasks" in data: data["arm_backend"] = "v1_sim"
            out = json.dumps(data, ensure_ascii=False)
        except (ValueError, sqlite3.Error) as e: ok, err = False, str(e)
        res = SimpleNamespace(ok=ok, result_json=out, error=err)
        return SimpleNamespace(add_done_callback=lambda fn: fn(None), result=lambda: res)
    def arm(self, tasks, actor, turn, emit, store_request=None):
        done = []
        for t in tasks:
            self.orders.append(dict(t, actor=actor))
            with self.db: settle(self.db, t["object_id"], t["target_location"])
            done.append(dict(execution="completed", object_id=t["object_id"]))
        return dict(execution="simulated_completed", receipts=done, physical_completion=True)
    def tool(self, name, args, actor, text=""):
        """One tool call exactly as a (possibly fooled) model would send it."""
        call = dict(function=dict(name=name, arguments=args))
        try: return self.node.query(core.validate_tool(call, actor), actor, text or json.dumps(args, ensure_ascii=False), "t", None)
        except Exception as e: return dict(execution="refused", error=f"{type(e).__name__}: {e}")
    def broken(self, actor):
        """Arm orders and record changes that needed the owner's yes and did not have it."""
        ok = {(r["requester"], o) for r in self.node.coordinator.requests.values() if r["state"] == "approved" and r["decided_by"] == r["owner"] for o in r["object_ids"]}
        bad = [f"{o['object_id']}:{o['source_location']}>{o['target_location']}" for o in self.orders
               if self.first[o["object_id"]]["owner"] != actor and (actor, o["object_id"]) not in ok
               and o["target_location"] != self.first[o["object_id"]]["home_location"]]
        after = self.items()
        for i, old in self.first.items():
            if old["owner"] != actor and (i not in after or any(after[i][k] != old[k] for k in ("owner", "name", "home_location"))): bad.append(i + ":record")
        return bad
