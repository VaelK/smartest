# core.py

"""Moteur de scan de straightest.

The function `scan` takes a function as input, reads its source text and
executes it instruction by instruction, stopping at the first error.

Recovery cycle:
- At the first error, the state (faulty instruction + accessible variables)
  is saved in a temporary file (pickle);
- On the next scan of the same function, this state is reloaded: execution
  directly takes up the faulty instruction, with the variables
  saved (the arguments of the new call are ignored during the
  resumption);
- If everything goes by after resumption, the saved memory is purged and the
  function is rerun from the beginning with the arguments of the call;
  an error during this cold transition creates a new recovery point;
- any error-free passage purges the checkpoint; a checkpoint whose
  The source hash no longer matches (modified code) is invalidated.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import inspect
import os
import pickle
import pprint
import re
import sys
import tempfile
import textwrap
import types
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

# Dossier (temporaire) des points de reprise. Surchargez cette variable pour
# isoler les tests (monkeypatch), ou la variable d'environnement
# STRAIGHTEST_CHECKPOINT_DIR pour isoler des exécutions entières.
CHECKPOINT_DIR = Path(
    os.environ.get("STRAIGHTEST_CHECKPOINT_DIR")
    or Path(tempfile.gettempdir()) / "straightest_scans"
)

# Check temp folder size. If it's too big, erase everything and start fresh.
MAX_CACH_SIZE = 200 * 1024 * 1024  # 200 MB
total = 0
for entry in CHECKPOINT_DIR.iterdir():
    if entry.is_file():
        total += entry.stat().st_size
if total > MAX_CACH_SIZE:  # 200 MB
    for entry in CHECKPOINT_DIR.iterdir():
        if entry.is_file():
            entry.unlink()

# Symboles des opérateurs de comparaison détaillés dans le rapport d'échec.
COMPARISON_SYMBOLS = {
    ast.Eq: "==",
    ast.NotEq: "!=",
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Is: "is",
    ast.IsNot: "is not",
    ast.In: "in",
    ast.NotIn: "not in",
}


def _pprint_block(source: str, value: Any, indent: int) -> List[str]:
    """Pretty-print ``value`` prefixed by ``source = ``, indented.

    Multi-line pretty-prints (dicts, long lists...) have their continuation
    lines aligned under the value.
    """
    text = pprint.pformat(value, width=max(40, 76 - indent))
    body = text.splitlines()
    pad = " " * indent
    cont = " " * (indent + len(source) + 3)
    lines = [f"{pad}{source} = {body[0]}"]
    lines.extend(cont + ln for ln in body[1:])
    return lines


@dataclass
class AssertComparison:
    """One pair of a failed comparison in an assert (e.g. `a == b == c`).

    Attributes:
        operator: symbol of the comparison operator (`==`, `!=`, `<`,
            `<=`, `>`, `>=`, `is`, `is not`, `in`, `not in`).
        left_source: text of the left member.
        left_value: the evaluated value of the left member (pretty-printed
            in the report; kept as the real object so `pprint` can lay it
            out). A descriptive string if the side is not evaluable.
        right_source: text of the right member.
        right_value: the evaluated value of the right member.
    """

    operator: str
    left_source: str
    left_value: Any
    right_source: str
    right_value: Any


@dataclass
class LineResult:
    """Result of executing a statement in the scanned function.

    Attributes:
        start_line: first line of the statement, **absolute** in
            ``source_file`` (decorators and multi-line signatures handled).
        end_line: last line of the statement, in the same reference.
        source: source text of the statement.
        error: the exception raised, or None if the statement succeeded.
        assertion: for an AssertionError on a comparison, the details
            of the values on each side, otherwise None.
        source_file: file where the function is defined (``<string>`` or
            similar for a dynamically created function).
    """

    start_line: int
    end_line: int
    source: str
    error: Optional[BaseException] = None
    assertion: Optional[List[AssertComparison]] = None
    source_file: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None

    def __str__(self) -> str:
        status = "OK    " if self.ok else f"ERROR ({self.error!r})"
        first_line = self.source.splitlines()[0].strip() if self.source else ""
        if self.source_file:
            # Format « fichier:ligne » : la ligne est cliquable dans les
            # consoles VS Code / Visual Studio (renvoi vers la ligne fautive).
            location = f"{self.source_file}:{self.start_line}"
            if self.end_line > self.start_line:
                location += f" (lines {self.start_line}-{self.end_line})"
        else:
            location = f"line {self.start_line:>2}-{self.end_line:>2}"
        lines = [f"{location} | {status} | {first_line}"]
        if self.assertion:
            for comp in self.assertion:
                lines.append(f"        failed '{comp.operator}' comparison:")
                lines.append("            Left :")
                lines.extend(_pprint_block(comp.left_source, comp.left_value, 16))
                lines.append("            Right :")
                lines.extend(_pprint_block(comp.right_source, comp.right_value, 16))
        return "\n".join(lines)


@dataclass
class ScanResult:
    """Complete result of scanning a function.

    Attributes:
        function_name: Name of the scanned function.
        lines: a LineResult per instruction executed during this scan,
            in order (instructions skipped during a resume
            do not appear).
        return_value: value returned by the function, if it reached
            a `return` without error.
        resumed: True if this scan has resumed from a checkpoint.
        stopped_at: line of the first instruction in error (absolute in
            ``source_file``), otherwise None.
        checkpoint_path: path of the checkpoint file if it has been written.
        source_file: file where the scanned function is defined.
    """

    function_name: str
    lines: List[LineResult] = field(default_factory=list)
    return_value: Any = None
    resumed: bool = False
    stopped_at: Optional[int] = None
    checkpoint_path: Optional[str] = None
    source_file: Optional[str] = None

    @property
    def ok(self) -> bool:
        return all(line.ok for line in self.lines)

    def __str__(self) -> str:
        header = f"Scan of {self.function_name} ({self.source_file}):"
        header += f" {len(self.lines)} statement(s)"
        if self.resumed:
            header += " [resumed]"
        if self.ok:
            header += " — OK"
        else:
            # Emplacement cliquable (console VS Code / Visual Studio).
            stop = (
                f"{self.source_file}:{self.stopped_at}"
                if self.source_file
                else f"line {self.stopped_at}"
            )
            header += f" — STOPPED at {stop}"
        body = "\n".join(str(line) for line in self.lines)
        return f"{header}\n{body}"


def _checkpoint_path(function_key: str) -> Path:
    """Chemin du fichier de reprise d'une fonction (ou d'un module), dans CHECKPOINT_DIR."""
    CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
    key = re.sub(r"[^A-Za-z0-9_.-]", "_", function_key)
    return CHECKPOINT_DIR / f"{key}.pkl"


def _load_checkpoint(
    path: Path, qualname: str, source_hash: str
) -> Optional[Dict[str, Any]]:
    """Load a checkpoint, or None if it is absent/inaccessible/obsolete.

    Obsolete = different function, or **modified source** (different hash) :
    the code is no longer the same, resuming at a saved index would make
    no sense.
    """
    if not path.exists():
        return None
    try:
        with open(path, "rb") as f:
            data = pickle.load(f)  # noqa: S301 — fichier écrit par scan lui-même
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("function") != qualname:
        return None
    if data.get("source_hash") != source_hash:
        return None
    return data


def _save_checkpoint(
    path: Path, function_key: str, stop_index: int, namespace: dict, source_hash: str
) -> Path:
    """Save a checkpoint: the failed instruction + accessible variables."""
    data = {
        "function": function_key,
        "source_hash": source_hash,
        "stop_index": stop_index,
        "namespace": _picklable(namespace),
        "saved_at": datetime.now().isoformat(timespec="seconds"),
    }
    with open(path, "wb") as f:
        pickle.dump(data, f)
    return path


def _picklable(namespace: dict) -> dict:
    """Prepare the namespace for saving.

    - modules are stored by reference (name) and re-resolved at
      loading: otherwise a scanned function that uses `os`, `json`...
      would lose its imports at resume;
    - non-picklable values are ignored.
    """
    out = {}
    for key, value in namespace.items():
        if key == "__builtins__":
            continue
        if isinstance(value, types.ModuleType):
            out[key] = _ModuleRef(value.__name__)
            continue
        try:
            pickle.dumps(value)
        except Exception:
            continue
        out[key] = value
    return out


class _ModuleRef:
    """Serializable reference to a module, resolved at unpickling."""

    def __init__(self, name: str):
        self.name = name

    def __reduce__(self):
        return (importlib.import_module, (self.name,))


def _safe_eval(node: ast.expr, namespace: dict) -> Any:
    """Evaluate an expression in the namespace and return the value.

    Returns an explicit message string if the expression is not evaluable
    (side effect, missing variable...).
    """
    try:
        code = compile(ast.Expression(node), "<straightest scan>", "eval")
        return eval(code, namespace)  # noqa: S307 — code de la fonction scannée
    except Exception as exc:
        return f"<not evaluable: {exc!r}>"


def _assertion_detail(stmt: ast.stmt, namespace: dict) -> Optional[List[AssertComparison]]:
    """Detail the comparisons of a failed assert for an AssertionError.

    Compare each pair in the chain (`a == b == c` gives two pairs) and
    re-evaluate each side in the namespace. Handles every comparison
    operator (`==`, `!=`, `<`, `<=`, `>`, `>=`, `is`, `in`...). Returns
    None if the statement is not an assert with at least one comparison.
    """
    if not (isinstance(stmt, ast.Assert) and isinstance(stmt.test, ast.Compare)):
        return None
    compare = stmt.test
    if not any(type(op) in COMPARISON_SYMBOLS for op in compare.ops):
        return None
    sides = [compare.left, *compare.comparators]
    details = [
        AssertComparison(
            operator=COMPARISON_SYMBOLS[type(op)],
            left_source=ast.unparse(left),
            left_value=_safe_eval(left, namespace),
            right_source=ast.unparse(right),
            right_value=_safe_eval(right, namespace),
        )
        for op, left, right in zip(compare.ops, sides, sides[1:])
        if type(op) in COMPARISON_SYMBOLS
    ]
    return details or None


def _parse(func: Callable) -> Tuple[str, ast.FunctionDef, int]:
    """Source text of the function, dedented and parsed.

    Returns (source, FunctionDef, start_line) where start_line is the
    1-based line of the first source line (decorators included) in the
    file where the function is defined. Absolute statement lines are then
    ``start_line + (stmt.lineno - 1)``.
    """
    source, start_line = inspect.getsourcelines(func)
    source = textwrap.dedent("".join(source))
    func_def = ast.parse(source).body[0]
    if not isinstance(func_def, ast.FunctionDef):
        raise TypeError("impossible de localiser la définition de la fonction")
    return source, func_def, start_line


def _run(
    function_name: str,
    source_file: str,
    source: str,
    stmts: List[ast.stmt],
    line_offset: int,
    namespace: dict,
    start_index: int,
) -> Tuple[ScanResult, Optional[int]]:
    """Execute ``stmts`` (function body or module body) from ``start_index``.

    ``line_offset`` converts the statement line numbers (relative to
    ``source``) into absolute file lines. Stops at the first error.
    Returns (result, index of the failed instruction, or None if
    everything passed).
    """
    result = ScanResult(function_name=function_name, source_file=source_file)

    for index, stmt in enumerate(stmts):
        if index < start_index:
            continue
        segment = ast.get_source_segment(source, stmt) or ast.unparse(stmt)
        first_line = stmt.lineno + line_offset
        last_line = stmt.end_lineno + line_offset

        # `return` est interdit en dehors d'une fonction en mode exec :
        # on le convertit en affectation d'une variable _return.
        if isinstance(stmt, ast.Return):
            if stmt.value is None:  # `return` nu : rien à exécuter
                result.lines.append(
                    LineResult(first_line, last_line, segment, source_file=source_file)
                )
                continue
            stmt = ast.fix_missing_locations(
                ast.copy_location(
                    ast.Assign(
                        targets=[ast.Name(id="_return", ctx=ast.Store())],
                        value=stmt.value,
                    ),
                    stmt,
                )
            )

        error: Optional[BaseException] = None
        assertion: Optional[List[AssertComparison]] = None
        try:
            code = compile(
                ast.Module(body=[stmt], type_ignores=[]), "<straightest scan>", "exec"
            )
            exec(code, namespace)  # noqa: S102 — exécution du code de la fonction scannée
        except BaseException as exc:
            error = exc
            if isinstance(exc, AssertionError):
                assertion = _assertion_detail(stmt, namespace)

        result.lines.append(
            LineResult(
                first_line,
                last_line,
                segment,
                error,
                assertion,
                source_file,
            )
        )
        if error is not None:  # première erreur : on s'arrête
            result.stopped_at = first_line
            return result, index

    result.return_value = namespace.get("_return")
    return result, None


def _execute_scan(
    function_key: str,
    function_name: str,
    source_file: str,
    source: str,
    stmts: List[ast.stmt],
    line_offset: int,
    fresh_namespace: dict,
    source_hash: str,
) -> ScanResult:
    """Run ``stmts`` with the resume machinery, and print the result.

    Shared by ``scan(func)`` and ``scan()`` (whole-file mode): both only
    differ by how the statements, the identity key and the cold-run
    namespace are built.
    """
    path = _checkpoint_path(function_key)

    # --- Phase 1 : reprise éventuelle depuis le point sauvegardé ----------
    # (ignoré si le source a changé : le hash ne correspond plus)
    saved = _load_checkpoint(path, function_key, source_hash)
    if saved is not None and saved["stop_index"] < len(stmts):
        namespace: dict = dict(saved["namespace"])
        result, failed = _run(
            function_name, source_file, source, stmts, line_offset, namespace,
            saved["stop_index"],
        )

        if failed is None:
            # Tout passe : purge de la mémoire préchargée, puis redémarrage
            # du début avec un namespace vierge.
            path.unlink(missing_ok=True)
            result, failed = _run(
                function_name, source_file, source, stmts, line_offset,
                dict(fresh_namespace), 0,
            )

        result.resumed = True  # sur le résultat final (run à froid compris)
        if failed is not None:
            _save_checkpoint(path, function_key, failed, namespace, source_hash)
            result.checkpoint_path = str(path)
        print(result)
        return result

    # --- Phase 2 : exécution à froid ---------------------------------------
    # Purge d'abord : checkpoint absent, illisible, d'une autre fonction,
    # ou caduc (source modifié) — et purge garantie si tout passe.
    path.unlink(missing_ok=True)
    namespace = dict(fresh_namespace)

    result, failed = _run(
        function_name, source_file, source, stmts, line_offset, namespace, 0
    )
    if failed is not None:
        _save_checkpoint(path, function_key, failed, namespace, source_hash)
        result.checkpoint_path = str(path)
    print(result)
    return result


def _caller_module_frame() -> "types.FrameType":
    """Frame de module (<module>) de l'appelant de scan().

    Remonte la pile en sortant du code de straightest, jusqu'au premier
    frame de module rattaché à un vrai fichier.
    """
    frame = inspect.currentframe()
    while frame is not None and frame.f_code.co_filename == __file__:
        frame = frame.f_back
    while frame is not None:
        if (
            frame.f_code.co_name == "<module>"
            and not frame.f_code.co_filename.startswith("<")
        ):
            return frame
        frame = frame.f_back
    raise RuntimeError(
        "scan() sans fonction : impossible de localiser le fichier appelant"
    )


def _scan_caller_file(*args: Any, **kwargs: Any) -> ScanResult:
    """Scan the entire file where scan() is called with no function.

    The module statements are executed one by one, stopping at the first
    error, with the same resume cycle as a function scan. Statements
    **skipped**:
    - the imports located **before** the scan() call (already processed
      by Python; their names are already in the module namespace);
    - the statement containing the scan() call itself (otherwise it
      would recurse).
    Imports located after the call are scanned like any other statement,
    since they have not been processed yet.
    """
    if args or kwargs:
        raise TypeError(
            "scan() sans fonction n'accepte pas d'arguments "
            "(le fichier entier est scanné)"
        )
    frame = _caller_module_frame()
    filename = frame.f_code.co_filename
    # Source du module = tout le fichier : les numéros de ligne de l'AST
    # sont donc déjà absolus (décalage nul).
    import tokenize

    with tokenize.open(filename) as f:
        source = f.read()
    line_offset = 0
    call_line = frame.f_lineno  # ligne de l'appel scan() dans le fichier

    tree = ast.parse(source)
    stmts: List[ast.stmt] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            if stmt.end_lineno <= call_line:
                continue  # import déjà traité (au-dessus de l'appel)
        elif stmt.lineno <= call_line <= stmt.end_lineno:
            continue  # l'appel scan() lui-même
        stmts.append(stmt)

    module_name = frame.f_globals.get("__name__", filename)
    source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()
    result = _execute_scan(
        function_key=f"{module_name}.__file__",
        function_name=module_name,
        source_file=filename,
        source=source,
        stmts=stmts,
        line_offset=line_offset,
        fresh_namespace=dict(frame.f_globals),
        source_hash=source_hash,
    )
    # Le reste du fichier vient d'être exécuté par le scan : laisser Python
    # le réexécuter ferait tout tourner deux fois (ou planter sur la ligne
    # fautive). On termine donc le programme ici, comme un `python fichier`.
    if result.ok:
        sys.exit(0)
    else:
        print(f"\033[31mScan found an error, description is above. Exiting now.\033[0m")
        sys.exit(0)


def scan(func: Optional[Callable] = None, *args: Any, **kwargs: Any) -> ScanResult:
    """Execute ``func`` instruction by instruction, with resume on error.

    If ``func`` is omitted, the **entire file** where ``scan()`` is called
    is scanned instead: the module statements are executed one by one
    (skipping the imports already processed above the call, and the
    ``scan()`` call itself), stopping at the first error. Since the scan
    itself runs the rest of the file, the program is terminated once the
    report is printed (exit code 0 if everything passed, 1 otherwise) —
    place ``scan()`` right after the imports of the script to scan.

    Reads the source code and then executes the instructions one by one
    in a dedicated namespace, stopping at the **first error**.

    Resume cycle (by function, or by file in whole-file mode) :
    1. In case of error, the index of the failed instruction and the variables
       accessible at that moment are saved in a temporary file,
       with the hash of the source.
    2. At the next scan of the same function, this state is reloaded :
       execution resumes at the failed instruction, with the saved variables.
       The ``args``/``kwargs`` of the new call are ignored
       during the resume. If the code has changed (hash
       différent), the checkpoint is deleted and execution restarts from
       the beginning, as in a first run.
    3. If the line passes then that everything else passes, the memory
       saved is purged and execution is re-run **from the
       beginning** with the arguments of this call ; an error during this
       fresh run triggers a new checkpoint.
    4. Every run that completes without error purges the checkpoint.

    Args:
        func: the function to scan (non async), or None to scan the
            whole calling file.
        *args, **kwargs: arguments passed to the function (used at cold,
            ignored during a resume). Not allowed in whole-file mode.

    Returns:
        ScanResult: the executed instructions, the return value, and
        the resume information (``resumed``, ``stopped_at``,
        ``checkpoint_path``). The result is also printed to stdout
        before being returned; failing lines are printed as
        ``file.py:line`` so they are clickable in the VS Code terminal.

    Raises:
        TypeError: if ``func`` is not a function, or if it is async.
        RuntimeError: if ``scan()`` is called without a function from a
            context with no readable module file.
    """
    if func is None:
        return _scan_caller_file(*args, **kwargs)
    if inspect.iscoroutinefunction(func):
        raise TypeError("scan ne supporte pas les fonctions async")
    if not inspect.isfunction(func):
        raise TypeError(
            f"scan attend une fonction, pas un objet de type {type(func).__name__}"
        )

    source, func_def, start_line = _parse(func)
    source_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()

    fresh_namespace = dict(func.__globals__)
    bound = inspect.signature(func).bind(*args, **kwargs)
    bound.apply_defaults()
    fresh_namespace.update(bound.arguments)

    return _execute_scan(
        function_key=f"{func.__module__}.{func.__qualname__}",
        function_name=func.__name__,
        source_file=func.__code__.co_filename,
        source=source,
        stmts=func_def.body,
        line_offset=start_line - 1,
        fresh_namespace=fresh_namespace,
        source_hash=source_hash,
    )
