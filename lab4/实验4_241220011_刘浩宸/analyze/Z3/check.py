"""Check the two catalog rejection guards. Run with a path to boan/catalog.py."""

import argparse
import ast
import datetime as dt
import hashlib
import json
import operator
from pathlib import Path

import z3


COMPARISONS = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}


def translate(node, names):
    """Translate the integer expression subset used by these two guards."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return z3.IntVal(node.value)
    if isinstance(node, ast.Name):
        return names[node.id]
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        return names[node.value.id][ast.literal_eval(node.slice)]
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return z3.Not(translate(node.operand, names))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Sub):
        return translate(node.left, names) - translate(node.right, names)
    if isinstance(node, ast.Call) and ast.unparse(node.func) == "max" and len(node.args) == 2:
        left, right = (translate(arg, names) for arg in node.args)
        return z3.If(left >= right, left, right)
    if isinstance(node, ast.Compare):
        terms = [translate(term, names) for term in [node.left, *node.comparators]]
        return z3.And(*[
            COMPARISONS[type(op)](terms[i], terms[i + 1])
            for i, op in enumerate(node.ops)
        ])
    raise ValueError(f"Unsupported AST at line {node.lineno}: {ast.dump(node)}")


def assignment(scope, name):
    value, = [
        stmt.value for stmt in scope.body if isinstance(stmt, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == name for t in stmt.targets)
    ]
    return value


def rejection(function, diagnostic):
    guard, = [
        stmt for stmt in function.body if isinstance(stmt, ast.If)
        and len(stmt.body) == 1 and isinstance(stmt.body[0], ast.Raise)
        and diagnostic in ast.unparse(stmt.body[0])
    ]
    return guard


def difference(name, guard, source, accepts, expected, domain, fields):
    solver = z3.Optimize()
    solver.add(*domain, accepts != expected)
    for variable in fields.values():
        solver.minimize(variable)
    status = solver.check()
    if status == z3.unknown:
        raise RuntimeError(solver.reason_unknown())
    result = {
        "property": name,
        "line": guard.lineno,
        "reject_if": ast.get_source_segment(source, guard.test),
        "result": str(status),
    }
    if status == z3.sat:
        model = solver.model()
        result["witness"] = {
            key: model.eval(value).as_long() for key, value in fields.items()
        }
        result["accepts"] = z3.is_true(model.eval(accepts))
        result["expected_accepts"] = z3.is_true(model.eval(expected))
    return result


def check(path):
    data = path.read_bytes()
    source = data.decode("utf-8")
    tree = ast.parse(source)
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

    count = z3.Int("count")
    stay_limit = ast.literal_eval(assignment(tree, "_MAX_STAY"))
    stay_guard = rejection(functions["stay_dates"], "入住区间须为")
    stay_rejects = translate(stay_guard.test, {"count": count, "_MAX_STAY": stay_limit})
    max_days = (dt.date.max - dt.date.min).days
    duration = difference(
        "stay_dates.duration", stay_guard, source, z3.Not(stay_rejects),
        z3.And(count >= 1, count <= 365),
        [count >= -max_days, count <= max_days], {"count": count},
    )

    capacity, occupied, rooms, retained = z3.Ints("capacity occupied rooms retained")
    fields = {"capacity": capacity, "occupied": occupied, "rooms": rooms, "retained": retained}
    names = {"rooms": rooms, "retained": retained, "row": {"capacity": capacity, "occupied": occupied}}
    night = functions["_night"]
    for target in ("added", "remaining"):
        names[target] = translate(assignment(night, target), names)
    room_guard = rejection(night, "余量不足")
    room_rejects = translate(room_guard.test, names)
    # Free supply and the allocation already held can together cover the request.
    can_supply = rooms <= capacity - occupied + retained
    room_limit = 10_000
    constraints = [
        0 <= capacity, capacity <= room_limit, 0 <= occupied, occupied <= capacity,
        1 <= rooms, rooms <= room_limit, 0 <= retained, retained <= occupied,
    ]
    stock = difference(
        "_night.capacity", room_guard, source, z3.Not(room_rejects),
        can_supply, constraints, fields,
    )
    return {
        "solver": f"Z3 {z3.get_version_string()}",
        "catalog_sha256": hashlib.sha256(data).hexdigest(),
        "checks": [duration, stock],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    print(json.dumps(check(args.source), indent=2, ensure_ascii=False))
