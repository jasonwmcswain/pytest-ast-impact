"""Built-in Layer 1 pure-AST dependency-injection adapters."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import Path

from pytest_ast_impact.config import match_glob
from pytest_ast_impact.di.base import (
    AnalysisContext,
    DIEdge,
    ModuleInfo,
    resolve_dotted_to_module,
    resolve_symbol_to_module,
    unwrap_expr_name,
)

_FASTAPI_DEPENDENCY_CALLS: frozenset[str] = frozenset({"Depends", "Security"})

_DI_PROVIDER_NAMES: frozenset[str] = frozenset(
    {
        "Factory",
        "Singleton",
        "Callable",
        "Resource",
        "Object",
        "ThreadSafeSingleton",
        "AbstractFactory",
        "AbstractSingleton",
    }
)

_CONTAINER_ONLY_CALLS: frozenset[str] = frozenset({"provide", "register_singleton"})


def _consumer_target(mod: ModuleInfo) -> str | Path:
    return mod.path if mod.is_test else mod.module_name


def _relative_posix(path: Path, worktree_root: Path) -> str:
    try:
        return path.relative_to(worktree_root).as_posix()
    except ValueError:
        return path.as_posix()


def _keyword_arg(call: ast.Call, *names: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg in names:
            return kw.value
    return None


def _resolve_callee_name(func: ast.expr, mod: ModuleInfo) -> tuple[str | None, str | None]:
    raw = unwrap_expr_name(func)
    if raw is None:
        return (None, None)

    parts = raw.split(".")
    for end in range(len(parts), 0, -1):
        prefix = ".".join(parts[:end])
        if prefix in mod.symbol_imports:
            imported_base = mod.symbol_imports[prefix]
            rest = ".".join(parts[end:])
            resolved = f"{imported_base}.{rest}" if rest else imported_base
            return (raw, resolved)

    return (raw, raw)


def _is_ignored_base(
    resolved_symbol: str,
    base_module: str,
    ignored_bases: frozenset[str],
) -> bool:
    if not ignored_bases:
        return False
    if resolved_symbol in ignored_bases or base_module in ignored_bases:
        return True
    bare_name = resolved_symbol.rsplit(".", 1)[-1]
    if bare_name in ignored_bases:
        return True
    return any(resolved_symbol.startswith(f"{ig}.") for ig in ignored_bases)


class SubtypeAdapter:
    """Emit `impl_module -> base_module` edges for subclasses of known source types."""

    name: str = "subtype"

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        seen: set[DIEdge] = set()
        for mod in ctx.modules.values():
            if mod.is_test:
                continue
            for node in ast.walk(mod.tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                for base in node.bases:
                    resolved_symbol, base_module = resolve_symbol_to_module(
                        base, mod, ctx.known_src_modules
                    )
                    if resolved_symbol is None or base_module is None:
                        continue
                    if base_module == mod.module_name or base_module not in ctx.known_src_modules:
                        continue
                    if _is_ignored_base(resolved_symbol, base_module, ctx.ignored_bases):
                        continue
                    edge = DIEdge(
                        provider=mod.module_name,
                        consumer=base_module,
                        kind="subtype",
                        adapter=self.name,
                        detail=f"{node.name}({resolved_symbol})",
                    )
                    if edge not in seen:
                        seen.add(edge)
                        yield edge


class FastAPIAdapter:
    """Detect FastAPI `dependency_overrides`, `Depends(...)`, and `Security(...)` wiring."""

    name: str = "fastapi"

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        seen: set[DIEdge] = set()
        for mod in ctx.modules_by_path.values():
            consumer = _consumer_target(mod)
            for node in ast.walk(mod.tree):
                if isinstance(node, ast.Assign):
                    for edge in self._extract_override_edges(node, mod, consumer, ctx):
                        if edge not in seen:
                            seen.add(edge)
                            yield edge
                elif isinstance(node, ast.Call):
                    depends_edge = self._extract_depends_edge(node, mod, consumer, ctx)
                    if depends_edge is not None and depends_edge not in seen:
                        seen.add(depends_edge)
                        yield depends_edge

    def _extract_override_edges(
        self,
        node: ast.Assign,
        mod: ModuleInfo,
        consumer: str | Path,
        ctx: AnalysisContext,
    ) -> Iterable[DIEdge]:
        for target in node.targets:
            if not (
                isinstance(target, ast.Subscript)
                and isinstance(target.value, ast.Attribute)
                and target.value.attr == "dependency_overrides"
            ):
                continue

            orig_sym, orig_mod = resolve_symbol_to_module(target.slice, mod, ctx.known_src_modules)
            if orig_mod is None or orig_mod not in ctx.known_src_modules:
                continue

            override_sym, override_mod = resolve_symbol_to_module(
                node.value, mod, ctx.known_src_modules
            )
            detail = f"dependency_overrides[{orig_sym or orig_mod}] = {override_sym or '<expr>'}"

            if (
                override_mod is not None
                and override_mod in ctx.known_src_modules
                and override_mod != orig_mod
            ):
                yield DIEdge(
                    provider=override_mod,
                    consumer=orig_mod,
                    kind="di_override",
                    adapter=self.name,
                    detail=detail,
                )

            if mod.is_test or (consumer and consumer != orig_mod):
                yield DIEdge(
                    provider=orig_mod,
                    consumer=consumer,
                    kind="di_override",
                    adapter=self.name,
                    detail=detail,
                )

    def _extract_depends_edge(
        self,
        node: ast.Call,
        mod: ModuleInfo,
        consumer: str | Path,
        ctx: AnalysisContext,
    ) -> DIEdge | None:
        raw, resolved = _resolve_callee_name(node.func, mod)
        if raw is None or resolved is None:
            return None

        resolved_leaf = resolved.rsplit(".", 1)[-1]
        raw_leaf = raw.rsplit(".", 1)[-1]
        if resolved_leaf in _FASTAPI_DEPENDENCY_CALLS:
            callee_name = resolved_leaf
        elif raw_leaf in _FASTAPI_DEPENDENCY_CALLS:
            callee_name = raw_leaf
        else:
            return None

        dep_expr = node.args[0] if node.args else _keyword_arg(node, "dependency")
        if dep_expr is None:
            return None

        dep_sym, provider_mod = resolve_symbol_to_module(dep_expr, mod, ctx.known_src_modules)
        if provider_mod is None or provider_mod not in ctx.known_src_modules:
            return None
        if not mod.is_test and (not consumer or provider_mod == mod.module_name):
            return None

        return DIEdge(
            provider=provider_mod,
            consumer=consumer,
            kind="di_binding",
            adapter=self.name,
            detail=f"{callee_name}({dep_sym or provider_mod})",
        )


class DependencyInjectorAdapter:
    """Detect `dependency-injector` provider registrations and `container.wire(...)` calls."""

    name: str = "dependency_injector"

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        seen: set[DIEdge] = set()
        for mod in ctx.modules_by_path.values():
            consumer = _consumer_target(mod)
            for node in ast.walk(mod.tree):
                if not isinstance(node, ast.Call):
                    continue
                if isinstance(node.func, ast.Attribute) and node.func.attr == "wire":
                    for edge in self._extract_wire_edges(node, mod, ctx):
                        if edge not in seen:
                            seen.add(edge)
                            yield edge
                    continue

                provider_edge = self._extract_provider_edge(node, mod, consumer, ctx)
                if provider_edge is not None and provider_edge not in seen:
                    seen.add(provider_edge)
                    yield provider_edge

    def _extract_provider_edge(
        self,
        node: ast.Call,
        mod: ModuleInfo,
        consumer: str | Path,
        ctx: AnalysisContext,
    ) -> DIEdge | None:
        raw, resolved = _resolve_callee_name(node.func, mod)
        if raw is None or resolved is None:
            return None

        resolved_leaf = resolved.rsplit(".", 1)[-1]
        raw_leaf = raw.rsplit(".", 1)[-1]
        if resolved_leaf in _DI_PROVIDER_NAMES:
            provider_kind = resolved_leaf
        elif raw_leaf in _DI_PROVIDER_NAMES:
            provider_kind = raw_leaf
        else:
            return None

        target_expr = node.args[0] if node.args else _keyword_arg(node, "provides")
        if target_expr is None:
            return None

        target_sym, target_mod = resolve_symbol_to_module(target_expr, mod, ctx.known_src_modules)
        if target_mod is None or target_mod not in ctx.known_src_modules:
            return None
        if not mod.is_test and (not consumer or target_mod == mod.module_name):
            return None

        return DIEdge(
            provider=target_mod,
            consumer=consumer,
            kind="di_binding",
            adapter=self.name,
            detail=f"{provider_kind}({target_sym or target_mod})",
        )

    def _extract_wire_edges(
        self,
        node: ast.Call,
        mod: ModuleInfo,
        ctx: AnalysisContext,
    ) -> Iterable[DIEdge]:
        if not isinstance(node.func, ast.Attribute):
            return
        modules_expr = _keyword_arg(node, "modules")
        if modules_expr is None and len(node.args) >= 1:
            modules_expr = node.args[0]

        packages_expr = _keyword_arg(node, "packages")
        if packages_expr is None and len(node.args) >= 2:
            packages_expr = node.args[1]

        if modules_expr is None and packages_expr is None:
            return

        _, obj_mod = resolve_symbol_to_module(node.func.value, mod, ctx.known_src_modules)
        container_mod = obj_mod if obj_mod is not None else mod.module_name
        if not container_mod:
            return

        if isinstance(modules_expr, (ast.List, ast.Tuple, ast.Set)):
            for elt in modules_expr.elts:
                wired_mod = self._resolve_wire_module_element(elt, mod, ctx.known_src_modules)
                if (
                    wired_mod is not None
                    and wired_mod in ctx.known_src_modules
                    and wired_mod != container_mod
                ):
                    yield DIEdge(
                        provider=container_mod,
                        consumer=wired_mod,
                        kind="di_binding",
                        adapter=self.name,
                        detail=f"wire(modules=[{wired_mod}])",
                    )

        if isinstance(packages_expr, (ast.List, ast.Tuple, ast.Set)):
            sorted_known = sorted(ctx.known_src_modules)
            for elt in packages_expr.elts:
                pkg_name = self._resolve_wire_package_element(elt, mod, ctx.known_src_modules)
                if not pkg_name:
                    continue
                prefix = f"{pkg_name}."
                for candidate in sorted_known:
                    if (candidate == pkg_name or candidate.startswith(prefix)) and (
                        candidate != container_mod
                    ):
                        yield DIEdge(
                            provider=container_mod,
                            consumer=candidate,
                            kind="di_binding",
                            adapter=self.name,
                            detail=f"wire(packages=[{pkg_name}])",
                        )

    @staticmethod
    def _resolve_wire_module_element(
        elt: ast.expr,
        mod: ModuleInfo,
        known_src_modules: frozenset[str],
    ) -> str | None:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            return resolve_dotted_to_module(elt.value, known_src_modules)
        if isinstance(elt, ast.Name) and elt.id == "__name__":
            return mod.module_name if mod.module_name in known_src_modules else None
        _, wired_mod = resolve_symbol_to_module(elt, mod, known_src_modules)
        return wired_mod

    @staticmethod
    def _resolve_wire_package_element(
        elt: ast.expr,
        mod: ModuleInfo,
        known_src_modules: frozenset[str],
    ) -> str | None:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            return elt.value
        sym, pkg_mod = resolve_symbol_to_module(elt, mod, known_src_modules)
        return pkg_mod or sym


class InjectorPunqAdapter:
    """Detect `injector`, `punq`, and container-scoped generic DI bindings."""

    name: str = "injector_punq"

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        seen: set[DIEdge] = set()
        for mod in ctx.modules_by_path.values():
            rel_posix = _relative_posix(mod.path, ctx.worktree_root)
            is_container_mod = any(match_glob(rel_posix, pat) for pat in ctx.container_modules)
            for node in ast.walk(mod.tree):
                if not isinstance(node, ast.Call):
                    continue
                edge = self._extract_binding_edge(node, mod, is_container_mod, ctx)
                if edge is not None and edge not in seen:
                    seen.add(edge)
                    yield edge

    def _extract_binding_edge(
        self,
        node: ast.Call,
        mod: ModuleInfo,
        is_container_mod: bool,
        ctx: AnalysisContext,
    ) -> DIEdge | None:
        call_name: str
        iface_expr: ast.expr | None
        impl_expr: ast.expr | None

        if isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in {"bind", "multibind"}:
                call_name = attr
                iface_expr = node.args[0] if node.args else _keyword_arg(node, "interface")
                impl_expr = _keyword_arg(node, "to")
                if impl_expr is None and len(node.args) >= 2:
                    impl_expr = node.args[1]
            elif attr == "register":
                call_name = attr
                iface_expr = node.args[0] if node.args else _keyword_arg(node, "service")
                impl_expr = _keyword_arg(node, "factory", "instance")
                if impl_expr is None and len(node.args) >= 2:
                    impl_expr = node.args[1]
            elif is_container_mod and attr in _CONTAINER_ONLY_CALLS:
                call_name = attr
                iface_expr = node.args[0] if node.args else None
                impl_expr = _keyword_arg(node, "to", "impl", "factory", "instance")
                if impl_expr is None and len(node.args) >= 2:
                    impl_expr = node.args[1]
            else:
                return None
        elif (
            is_container_mod
            and isinstance(node.func, ast.Name)
            and node.func.id in _CONTAINER_ONLY_CALLS
        ):
            call_name = node.func.id
            iface_expr = node.args[0] if node.args else None
            impl_expr = _keyword_arg(node, "to", "impl", "factory", "instance")
            if impl_expr is None and len(node.args) >= 2:
                impl_expr = node.args[1]
        else:
            return None

        if iface_expr is None or impl_expr is None:
            return None

        iface_sym, iface_mod = resolve_symbol_to_module(iface_expr, mod, ctx.known_src_modules)
        impl_sym, impl_mod = resolve_symbol_to_module(impl_expr, mod, ctx.known_src_modules)
        if (
            iface_mod is None
            or impl_mod is None
            or iface_mod not in ctx.known_src_modules
            or impl_mod not in ctx.known_src_modules
            or impl_mod == iface_mod
        ):
            return None

        return DIEdge(
            provider=impl_mod,
            consumer=iface_mod,
            kind="di_binding",
            adapter=self.name,
            detail=f"{call_name}({iface_sym or iface_mod} -> {impl_sym or impl_mod})",
        )


class PytestPluginsAdapter:
    """Detect module-level `pytest_plugins` declarations in test and conftest files."""

    name: str = "pytest_plugins"

    def extract_edges(self, ctx: AnalysisContext) -> Iterable[DIEdge]:
        seen: set[DIEdge] = set()
        for mod in ctx.modules_by_path.values():
            if not isinstance(mod.tree, ast.Module):
                continue
            for stmt in mod.tree.body:
                value = self._extract_plugins_value(stmt)
                if value is None:
                    continue
                for plugin_mod in self._extract_plugin_strings(value):
                    edge = DIEdge(
                        provider=plugin_mod,
                        consumer=mod.path,
                        kind="pytest_plugin",
                        adapter=self.name,
                        detail=f"pytest_plugins={plugin_mod}",
                    )
                    if edge not in seen:
                        seen.add(edge)
                        yield edge

    @staticmethod
    def _extract_plugins_value(stmt: ast.stmt) -> ast.expr | None:
        if isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in stmt.targets):
                return stmt.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "pytest_plugins"
        ):
            return stmt.value
        return None

    @staticmethod
    def _extract_plugin_strings(value: ast.expr) -> list[str]:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            cleaned = value.value.strip()
            return [cleaned] if cleaned else []
        if isinstance(value, (ast.List, ast.Tuple)):
            result: list[str] = []
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    cleaned = elt.value.strip()
                    if cleaned:
                        result.append(cleaned)
            return result
        return []
