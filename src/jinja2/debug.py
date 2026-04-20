import sys
import typing as t
from types import CodeType
from types import TracebackType

from .exceptions import TemplateSyntaxError
from .utils import internal_code
from .utils import missing

if t.TYPE_CHECKING:
    from .runtime import Context


def _enrich_exception_context(
    exc_value: BaseException, tb: TracebackType | None
) -> None:
    """Attach template variable context to the exception if it supports
    the ``template_debug_context`` attribute. This captures the template
    variables that were in scope when the error occurred, which is useful
    for logging and diagnostic tools.

    :param exc_value: The exception being processed.
    :param tb: The traceback frame from which to extract template locals.
    """
    from .exceptions import TemplateRuntimeError

    if not isinstance(exc_value, TemplateRuntimeError):
        return
    if exc_value.template_debug_context is not None:
        return
    if tb is None:
        return

    template_locals = get_template_locals(tb.tb_frame.f_locals)
    if template_locals:
        exc_value.template_debug_context = template_locals


def rewrite_traceback_stack(source: str | None = None) -> BaseException:
    """Rewrite the current exception to replace any tracebacks from
    within compiled template code with tracebacks that look like they
    came from the template source.

    This must be called within an ``except`` block.

    :param source: For ``TemplateSyntaxError``, the original source if
        known.
    :return: The original exception with the rewritten traceback.
    """
    _, exc_value, tb = sys.exc_info()
    exc_value = t.cast(BaseException, exc_value)
    tb = t.cast(TracebackType, tb)

    if isinstance(exc_value, TemplateSyntaxError) and not exc_value.translated:
        exc_value.translated = True
        exc_value.source = source
        # Remove the old traceback, otherwise the frames from the
        # compiler still show up.
        exc_value.with_traceback(None)
        # Outside of runtime, so the frame isn't executing template
        # code, but it still needs to point at the template.
        tb = fake_traceback(
            exc_value, None, exc_value.filename or "<unknown>", exc_value.lineno
        )
    else:
        # Skip the frame for the render function.
        tb = tb.tb_next

    stack = []

    # Build the stack of traceback object, replacing any in template
    # code with the source file and line information.
    while tb is not None:
        # Skip frames decorated with @internalcode. These are internal
        # calls that aren't useful in template debugging output.
        if tb.tb_frame.f_code in internal_code:
            tb = tb.tb_next
            continue

        template = tb.tb_frame.f_globals.get("__jinja_template__")

        if template is not None:
            # Capture template context from the first template frame
            # for diagnostic enrichment.
            _enrich_exception_context(exc_value, tb)
            lineno = template.get_corresponding_lineno(tb.tb_lineno)
            fake_tb = fake_traceback(exc_value, tb, template.filename, lineno)
            stack.append(fake_tb)
        else:
            stack.append(tb)

        tb = tb.tb_next

    tb_next = None

    # Assign tb_next in reverse to avoid circular references.
    for tb in reversed(stack):
        tb.tb_next = tb_next
        tb_next = tb

    return exc_value.with_traceback(tb_next)


def fake_traceback(  # type: ignore
    exc_value: BaseException, tb: TracebackType | None, filename: str, lineno: int
) -> TracebackType:
    """Produce a new traceback object that looks like it came from the
    template source instead of the compiled code. The filename, line
    number, and location name will point to the template, and the local
    variables will be the current template context.

    :param exc_value: The original exception to be re-raised to create
        the new traceback.
    :param tb: The original traceback to get the local variables and
        code info from.
    :param filename: The template filename.
    :param lineno: The line number in the template source.
    """
    if tb is not None:
        # Replace the real locals with the context that would be
        # available at that point in the template.
        locals = get_template_locals(tb.tb_frame.f_locals)
        locals.pop("__jinja_exception__", None)
    else:
        locals = {}

    globals = {
        "__name__": filename,
        "__file__": filename,
        "__jinja_exception__": exc_value,
    }
    # Raise an exception at the correct line number.
    code: CodeType = compile(
        "\n" * (lineno - 1) + "raise __jinja_exception__", filename, "exec"
    )

    # Build a new code object that points to the template file and
    # replaces the location with a block name or macro name.
    location = _get_frame_location(
        tb.tb_frame.f_code.co_name if tb is not None else None
    )

    code = code.replace(co_name=location)

    # Execute the new code, which is guaranteed to raise, and return
    # the new traceback without this frame.
    try:
        exec(code, globals, locals)
    except BaseException:
        return sys.exc_info()[2].tb_next  # type: ignore


def _get_frame_location(function_name: str | None) -> str:
    """Determine a human-readable location description from the compiled
    template function name. The compiler uses naming conventions to
    distinguish between top-level code, blocks, and macros.

    :param function_name: The ``co_name`` from the compiled template
        code object, or ``None`` if no traceback frame is available.
    """
    if function_name is None:
        return "template"

    if function_name == "root":
        return "top-level template code"

    if function_name.startswith("block_"):
        return f"block {function_name[6:]!r}"

    if function_name == "macro":
        return "macro code"

    return "template"


def get_template_locals(real_locals: t.Mapping[str, t.Any]) -> dict[str, t.Any]:
    """Based on the runtime locals, get the context that would be
    available at that point in the template.
    """
    # Start with the current template context.
    ctx: Context | None = real_locals.get("context")

    if ctx is not None:
        data: dict[str, t.Any] = ctx.get_all().copy()
    else:
        data = {}

    # Might be in a derived context that only sets local variables
    # rather than pushing a context. Local variables follow the scheme
    # l_depth_name. Find the highest-depth local that has a value for
    # each name. A value of ``missing`` means the variable was not set
    # at that depth, so fall back to lower depths that have a real value.
    local_overrides: dict[str, dict[int, t.Any]] = {}

    for name, value in real_locals.items():
        if not name.startswith("l_"):
            # Not a template variable.
            continue

        try:
            _, depth_str, var_name = name.split("_", 2)
            depth = int(depth_str)
        except ValueError:
            continue

        local_overrides.setdefault(var_name, {})[depth] = value

    # Modify the context with any derived context. For each variable,
    # use the highest-depth non-missing value. If all depths are
    # missing, remove the variable from the output.
    for var_name, depth_map in local_overrides.items():
        value = missing

        for depth in sorted(depth_map.keys(), reverse=True):
            if depth_map[depth] is not missing:
                value = depth_map[depth]
                break

        if value is missing:
            data.pop(var_name, None)
        else:
            data[var_name] = value

    return data
