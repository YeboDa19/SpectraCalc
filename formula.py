"""Safe NumPy formula evaluator for SpectraCalc.

Expressions use names like nir, red, swir1 and optional parameter names.
Only arithmetic and a small function whitelist are accepted; eval() is never used.
"""
import ast
import numpy as np

FUNCTIONS = {
    "sqrt": np.sqrt, "abs": np.abs, "log": np.log, "exp": np.exp,
    "min": np.minimum, "max": np.maximum,
}
FUNCTION_ARITY = {"sqrt": 1, "abs": 1, "log": 1, "exp": 1, "min": 2, "max": 2}
BINOPS = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b,
          ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b,
          ast.Pow: lambda a, b: a ** b}
UNARY = {ast.UAdd: lambda a: a, ast.USub: lambda a: -a}


class FormulaError(ValueError):
    pass


def required_names(expression):
    """Return role/parameter identifiers after validating expression syntax."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise FormulaError("Formula syntax error: %s" % exc.msg)
    names = set()
    def walk(node):
        if isinstance(node, ast.Expression):
            walk(node.body)
        elif isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return
        elif isinstance(node, ast.Name):
            if node.id not in FUNCTIONS:
                names.add(node.id)
        elif isinstance(node, ast.BinOp) and type(node.op) in BINOPS:
            walk(node.left); walk(node.right)
        elif isinstance(node, ast.UnaryOp) and type(node.op) in UNARY:
            walk(node.operand)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS and not node.keywords:
            if len(node.args) != FUNCTION_ARITY[node.func.id]:
                raise FormulaError("Function %s requires %s argument(s)" % (node.func.id, FUNCTION_ARITY[node.func.id]))
            for arg in node.args: walk(arg)
        else:
            raise FormulaError("Unsupported expression element: %s" % type(node).__name__)
    walk(tree)
    return names


def validate_names(expression, roles, parameters=()):
    """Reject formula names not declared as roles or parameters."""
    names = required_names(expression)
    unknown = names - set(roles) - set(parameters)
    if unknown:
        raise FormulaError("Unsupported formula name(s): %s" % ", ".join(sorted(unknown)))
    return names


def evaluate(expression, values):
    """Evaluate a validated formula over scalars or NumPy arrays."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise FormulaError("Formula syntax error: %s" % exc.msg)
    missing = required_names(expression) - set(values)
    if missing:
        raise FormulaError("Missing values for: %s" % ", ".join(sorted(missing)))
    def run(node):
        if isinstance(node, ast.Expression): return run(node.body)
        if isinstance(node, ast.Constant): return node.value
        if isinstance(node, ast.Name):
            return FUNCTIONS[node.id] if node.id in FUNCTIONS else values[node.id]
        if isinstance(node, ast.BinOp): return BINOPS[type(node.op)](run(node.left), run(node.right))
        if isinstance(node, ast.UnaryOp): return UNARY[type(node.op)](run(node.operand))
        if isinstance(node, ast.Call): return FUNCTIONS[node.func.id](*(run(a) for a in node.args))
        raise FormulaError("Unsupported expression")
    try:
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            result = np.asarray(run(tree), dtype=np.float32)
    except (ArithmeticError, TypeError, ValueError, OverflowError) as exc:
        raise FormulaError("Could not evaluate formula: %s" % exc)
    return np.where(np.isfinite(result), result, np.nan)
