"""Static AST checks for model defaults and CLI wiring."""

import ast
import tomllib

_PAIR_SIZE = 2


def _named_assignment(statement: ast.stmt, name: str) -> tuple[ast.expr, ast.expr] | None:
    if (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and statement.targets[0].id == name
    ):
        return statement.targets[0], statement.value
    if (
        isinstance(statement, ast.AnnAssign)
        and isinstance(statement.target, ast.Name)
        and statement.target.id == name
        and statement.value is not None
    ):
        return statement.target, statement.value
    return None


def _configured_model(source: str) -> tuple[str, int]:
    data = tomllib.loads(source)
    defaults = data.get("defaults")
    if not isinstance(defaults, dict) or not isinstance(defaults.get("model"), str):
        raise TypeError("omniagent.toml must declare a string [defaults].model")
    in_defaults = False
    for line_number, line in enumerate(source.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("["):
            in_defaults = stripped == "[defaults]"
        elif in_defaults and "=" in stripped and stripped.partition("=")[0].strip() == "model":
            return defaults["model"], line_number
    raise ValueError("could not locate [defaults].model in omniagent.toml")


def _is_model_mapping(node: ast.AST) -> bool:
    if not isinstance(node, ast.DictComp) or not isinstance(node.key, ast.Name):
        return False
    target_name = node.key.id
    if not isinstance(node.value, ast.Call) or not isinstance(node.value.func, ast.Name):
        return False
    if node.value.func.id != "getattr" or len(node.value.args) != _PAIR_SIZE:
        return False
    first, second = node.value.args
    if not isinstance(first, ast.Name) or first.id != "args":
        return False
    if not isinstance(second, ast.Name) or second.id != node.key.id:
        return False
    if not any(
        isinstance(generator.iter, ast.Tuple)
        and any(
            isinstance(item, ast.Constant) and item.value == "model" for item in generator.iter.elts
        )
        and isinstance(generator.target, ast.Name)
        and generator.target.id == target_name
        for generator in node.generators
    ):
        return False
    if len(node.generators) != 1 or len(node.generators[0].ifs) != 1:
        return False
    guard = node.generators[0].ifs[0]
    return (
        isinstance(guard, ast.Compare)
        and isinstance(guard.left, ast.Call)
        and isinstance(guard.left.func, ast.Name)
        and guard.left.func.id == "getattr"
        and len(guard.left.args) == _PAIR_SIZE
        and isinstance(guard.left.args[0], ast.Name)
        and guard.left.args[0].id == first.id
        and isinstance(guard.left.args[1], ast.Name)
        and guard.left.args[1].id == target_name
        and len(guard.ops) == 1
        and isinstance(guard.ops[0], ast.IsNot)
        and len(guard.comparators) == 1
        and isinstance(guard.comparators[0], ast.Constant)
        and guard.comparators[0].value is None
    )


def _cli_model_lines(source: str) -> tuple[int, int, int]:
    module = ast.parse(source)
    named_functions = {
        name: [
            node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == name
        ]
        for name in ("parse_args", "cli_settings", "main")
    }
    if any(len(functions) != 1 for functions in named_functions.values()):
        raise ValueError("expected one top-level parse_args(), cli_settings(), and main()")
    parse_function = named_functions["parse_args"][0]
    cli_function = named_functions["cli_settings"][0]
    main_function = named_functions["main"][0]
    parser_creations = [
        statement
        for statement in parse_function.body
        if isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Attribute)
        and statement.value.func.attr == "ArgumentParser"
        and isinstance(statement.value.func.value, ast.Name)
        and statement.value.func.value.id == "argparse"
    ]
    parser_binding = None
    if len(parser_creations) == 1 and isinstance(parser_creations[0].targets[0], ast.Name):
        parser_binding = parser_creations[0].targets[0].id
    parser_assignments = (
        [
            node
            for node in ast.walk(parse_function)
            if isinstance(node, ast.Name)
            and node.id == parser_binding
            and isinstance(node.ctx, ast.Store)
        ]
        if parser_binding is not None
        else []
    )
    parser_groups = [
        statement
        for statement in parse_function.body
        if isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Attribute)
        and statement.value.func.attr == "add_argument_group"
        and isinstance(statement.value.func.value, ast.Name)
        and parser_binding is not None
        and statement.value.func.value.id == parser_binding
    ]
    group_binding = (
        parser_groups[0].targets[0].id
        if len(parser_groups) == 1 and isinstance(parser_groups[0].targets[0], ast.Name)
        else None
    )
    group_bindings = (
        [
            node
            for node in ast.walk(parse_function)
            if isinstance(node, ast.Name)
            and node.id == group_binding
            and isinstance(node.ctx, ast.Store)
        ]
        if group_binding is not None
        else []
    )
    flags = [
        statement.value
        for statement in parse_function.body
        if isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Attribute)
        and statement.value.func.attr == "add_argument"
        and isinstance(statement.value.func.value, ast.Name)
        and statement.value.func.value.id in {parser_binding, group_binding}
        and any(
            isinstance(arg, ast.Constant) and arg.value == "--model" for arg in statement.value.args
        )
    ]
    cli_parameters = [argument.arg for argument in cli_function.args.args]
    comprehensions = [node for node in ast.walk(cli_function) if isinstance(node, ast.DictComp)]
    mappings = [node for node in comprehensions if _is_model_mapping(node)]
    model_mapping_assignments = [
        statement
        for statement in cli_function.body
        if isinstance(statement, ast.AnnAssign)
        and isinstance(statement.target, ast.Name)
        and statement.value in mappings
    ]
    model_mapping_returns = [
        statement
        for statement in cli_function.body
        if isinstance(statement, ast.Return)
        and isinstance(statement.value, ast.Name)
        and len(model_mapping_assignments) == 1
        and isinstance(model_mapping_assignments[0].target, ast.Name)
        and statement.value.id == model_mapping_assignments[0].target.id
    ]
    if (
        cli_parameters != ["args"]
        or len(comprehensions) != 1
        or len(model_mapping_assignments) != 1
        or len(model_mapping_returns) != 1
        or model_mapping_assignments[0].lineno >= model_mapping_returns[0].lineno
    ):
        mappings = []
    parse_results = [
        statement
        for statement in parse_function.body
        if isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Attribute)
        and statement.value.func.attr == "parse_args"
        and isinstance(statement.value.func.value, ast.Name)
        and parser_binding is not None
        and statement.value.func.value.id == parser_binding
        and len(statement.value.args) == 1
        and isinstance(statement.value.args[0], ast.Name)
        and len(parse_function.args.args) == 1
        and statement.value.args[0].id == parse_function.args.args[0].arg
    ]
    parsed_binding = (
        parse_results[0].targets[0].id
        if len(parse_results) == 1 and isinstance(parse_results[0].targets[0], ast.Name)
        else None
    )
    parse_returns = [node for node in ast.walk(parse_function) if isinstance(node, ast.Return)]
    valid_parse_return = (
        len(parse_function.body) > 0
        and len(parse_returns) == 1
        and parse_function.body[-1] is parse_returns[0]
        and isinstance(parse_returns[0].value, ast.Name)
        and parsed_binding is not None
        and parse_returns[0].value.id == parsed_binding
    )
    main_parse = (
        main_function.body[0]
        if main_function.body and isinstance(main_function.body[0], ast.Assign)
        else None
    )
    live_binding = (
        main_parse.targets[0].id
        if isinstance(main_parse, ast.Assign)
        and len(main_parse.targets) == 1
        and isinstance(main_parse.targets[0], ast.Name)
        and isinstance(main_parse.value, ast.Call)
        and isinstance(main_parse.value.func, ast.Name)
        and main_parse.value.func.id == "parse_args"
        else None
    )
    resolve_calls = [
        node
        for node in ast.walk(main_function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "resolve"
    ]
    resolve_assignment = next(
        (
            statement
            for statement in main_function.body
            if isinstance(statement, ast.Try)
            and statement.body
            and isinstance(statement.body[0], ast.Assign)
            and isinstance(statement.body[0].value, ast.Call)
            and isinstance(statement.body[0].value.func, ast.Name)
            and statement.body[0].value.func.id == "resolve"
        ),
        None,
    )
    live_resolve = (
        resolve_assignment.body[0].value
        if resolve_assignment is not None
        and isinstance(resolve_assignment.body[0], ast.Assign)
        and isinstance(resolve_assignment.body[0].value, ast.Call)
        else None
    )
    resolves = [
        node
        for node in resolve_calls
        if node is live_resolve
        and node.args
        and isinstance(node.args[0], ast.Call)
        and isinstance(node.args[0].func, ast.Name)
        and node.args[0].func.id == "cli_settings"
        and len(node.args[0].args) == 1
        and isinstance(node.args[0].args[0], ast.Name)
        and live_binding is not None
        and node.args[0].args[0].id == live_binding
    ]
    resolve_try_index = (
        main_function.body.index(resolve_assignment) if resolve_assignment is not None else 0
    )
    returns_before_resolution = (
        any(
            isinstance(node, ast.Return)
            for statement in main_function.body[1:resolve_try_index]
            for node in ast.walk(statement)
        )
        if resolve_assignment is not None
        else True
    )
    if (
        len(flags) != 1
        or len(mappings) != 1
        or len(resolves) != 1
        or len(parse_results) != 1
        or not valid_parse_return
        or parser_binding is None
        or len(parser_assignments) != 1
        or parser_assignments[0] is not parser_creations[0].targets[0]
        or not parser_creations
        or len(parser_groups) != 1
        or group_binding is None
        or len(group_bindings) != 1
        or group_bindings[0] is not parser_groups[0].targets[0]
        or parser_groups[0].lineno >= flags[0].lineno
        or parser_creations[0].lineno >= flags[0].lineno
        or flags[0].lineno >= parse_results[0].lineno
        or live_binding is None
        or resolve_assignment is None
        or not resolve_assignment.body
        or resolve_assignment.body[0].lineno <= main_function.body[0].lineno
        or returns_before_resolution
    ):
        raise ValueError("could not prove --model reaches resolve() through cli_settings()")
    return flags[0].lineno, mappings[0].lineno, resolves[0].lineno
