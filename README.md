# straightest

Two-liner smart testing framework for python.
    1. Write simple assert to make your tests: No class, no need for one function par test.
    3. import straightest at the beginning of the file and add scan() just after.

It shows a clear report of what failed and where.
It stops at first failure, report it to allow you to fix it. 
At next run it resumes juste where it last failed, so you skip the part that was already ok.

`scan` takes also a function as input, reads its source code and executes it
statement by statement, stopping at the first error — then knows how to
resume from where it stopped.

## Install

```bash
pip install straightest
```

Or from source:

```bash
git clone <repository>
cd straightest
pip install -e .
```

## Quick start
### Scan the current file: just insert import and scan() juste after the import
```python
import json
from straightest.core import scan

scan()

config = {"host": "localhost", "port": 8080}
assert config["port"] >= 1024
assert config == {"host": "mistake", "port": 8080}
```

Output:

```
Scan of __main__ (D:\path_to_your_file.py): 3 statement(s) — STOPPED at D:\path_to_your_file.py:8
D:\path_to_your_file.py:6 | OK     | config = {"host": "localhost", "port": 8080}
D:\path_to_your_file.py:7 | OK     | assert config["port"] >= 1024
D:\path_to_your_file.py:8 | ERROR (AssertionError()) | assert config == {"host": "mistake", "port": 8080}
        failed '==' comparison:
            Left :
                config = {'host': 'localhost', 'port': 8080}
            Right :
                {'host': 'mistake', 'port': 8080} = {'host': 'mistake', 'port': 8080}
Scan found an error, description is above. Exiting now.
```

### Scan a particular function: insert import and scan(my_func) where my_func is the name of the function
```python
from straightest import scan

def compute_average(x):
    total = x * 2
    average = total / 3
    assert average == 5.0, "the average must be 5"
    return average

result = scan(compute_average, 7)
print(result)
```

Output:

```
Scan of compute_average (example.py): 3 statement(s) — STOPPED at line 6
line  4- 4 | OK     | total = x * 2
line  5- 5 | OK     | average = total / 3
line  6- 6 | ERROR (AssertionError('the average must be 5')) | assert average == 5.0, "the average must be 5"
        failed '==' comparison:
            average = 4.666666666666667
            5.0 = 5.0
```

Line numbers are **absolute** positions in the source file where the
function is defined, so you can jump straight to them in your editor.

The `ScanResult` is also usable programmatically:

```python
result.ok              # False: at least one statement failed
result.return_value    # return value if the function ran to completion
result.stopped_at      # absolute line of the failing statement
result.source_file     # file where the scanned function is defined
result.resumed         # True if this scan resumed from a checkpoint
result.lines[-1].error # the raised exception
```

Simply call `scan(compute_average, 7)` again after fixing the context:
the scan automatically resumes from where it stopped (see How it works).

## How it works

1. **Reading the source**: `scan` retrieves the function's source text
   (`inspect.getsource`), dedents it and splits it into statements with the
   `ast` module. A statement may be a multi-line block: a `for` loop and its
   body are a single step.
2. **Statement-by-statement execution**: each statement is executed via
   `exec` in a dedicated namespace (a copy of the function's globals plus
   the arguments bound as in a normal call, default values included). The
   statements do **not** run exactly as in a normal call: they go through
   the engine one at a time.
3. **Stop at the first error**: the failing statement and every variable
   accessible at that moment are saved to a temporary file (pickle) — the
   *checkpoint* — along with the hash of the source.
   Each time you launch scan, straghtest with check the cach size. If it 
   exceed 200Mo it cleans it to prevent accumulating large temporary files.
   You can change that limit by changing MAX_CACH_SIZE in core.py.
4. **Resuming**: on the next scan of the same function, the checkpoint is
   loaded and execution resumes directly at the failing statement, with the
   saved variables (the arguments of the new call are ignored while
   resuming). If the line now passes and everything after it passes too,
   the checkpoint is purged and the function is re-executed **from the
   beginning** with the arguments of that call.
5. **Hash invalidation**: if the function's code changed since the
   checkpoint (different SHA-256 hash of the source), the checkpoint is
   deleted and the function starts over, as on a first run.
6. **Automatic purge**: any run that ends without error deletes the
   checkpoint. In a steady state, a file only exists for a function that is
   currently failing.
7. **Assertion details**: an `AssertionError` on a comparison with `==` is
   enriched with the value of each operand, evaluated in the namespace of
   the moment (chained comparisons `a == b == c` included).
8. **Absolute line numbers**: reported lines (`start_line`, `end_line`,
   `stopped_at`) are absolute positions in the source file (`source_file`),
   decorators and multi-line signatures handled — jump straight to them in
   your editor.

## Limitations

- **Impure functions: unreliable results.** The values shown in the
  assertion details are **re-evaluated after the failure**, not captured on
  the fly. For a pure expression (`total`, `average`), the result is exact;
  for an impure expression (a function with side effects, a read from an
  external resource, a generator...), re-evaluation may produce a value
  **different from the one at failure time** — the displayed diagnosis can
  then be misleading. Likewise, the failing statement is **re-executed**
  when resuming: if it has side effects, they will happen a second time.
- **Restored variables are frozen copies.** The checkpoint serializes the
  variables by value (`pickle`) at failure time. While resuming, the saved
  variables do not "see" external changes made since then: the failing line
  will only "pass" on the next scan if its behavior depends on something
  outside the namespace (a file, an environment variable, a clock...).
  Modules are the exception: they are restored by reference and stay live.
- **Non-serializable variables are dropped.** A value that cannot be
  pickled (open connection, lock, system resource...) is absent from the
  checkpoint; resuming will raise a `NameError` on that variable.
- **Statement granularity, not physical lines.** A multi-line
  `for`/`if`/`try` block is executed as a single step: the scan does not
  stop in the middle of a block.
- **Async functions are not supported** (`TypeError`).
- **Dynamically created functions.** A function defined via `exec` or in a
  REPL reports `<string>` (or similar) as `source_file`: line numbers are
  internally consistent but point to no editable file.
- **`exec` under the hood.** `scan` executes the scanned function's code:
  do not use it on code you did not write.
- **Manual purge.** Checkpoints live in a temporary folder, one file per
  function:

  - Windows: `%TEMP%\straightest_scans\` (usually
    `C:\Users\<you>\AppData\Local\Temp\straightest_scans\`)
  - Linux / macOS: `$TMPDIR/straightest_scans/`, in practice
    `/tmp/straightest_scans/`

  Each time you launch scan, straghtest with check the cach size. If it 
  exceed 200Mo it cleans it to prevent accumulating large temporary files.
  This folder can be purged manually: delete it to start
  from scratch (`rm -rf` / delete in your file explorer). It will be
  recreated at the next failing scan.
