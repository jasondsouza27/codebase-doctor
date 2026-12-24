"""
Unit tests for Tree-sitter AST parsing across JavaScript, TypeScript, C/C++/Arduino, and Go,
including what happens when Tree-sitter fails on a file.
"""

from pathlib import Path

import pytest

from codebase_doctor.cpp_parser import CppVisitor
from codebase_doctor.doctor import CodebaseDoctor
from codebase_doctor.go_parser import GoVisitor
from codebase_doctor.js_parser import JSVisitor
from codebase_doctor.models import EdgeType, SymbolType
from codebase_doctor.parser import CodeParser
from codebase_doctor.parser_base import TreeSitterVisitor


def parse(path, source_code):
    """Returns ({qualified name: symbol}, [(source, edge type, target)])."""
    symbols, edges = CodeParser(repo_root=Path(".")).parse_file(Path(path), source_code=source_code)
    return {s.qualified_name: s for s in symbols}, [(e.source, e.edge_type, e.target) for e in edges]


def test_treesitter_javascript_ast_extraction():
    js_code = """
import { formatCurrency } from './utils';
const axios = require('axios');

export class PaymentClient extends BaseClient {
    async processPayment(amount) {
        if (amount <= 0) {
            throw new Error("Invalid amount");
        }
        return await axios.post('/pay', { amount });
    }
}

export const calculateTax = (amount, rate = 0.1) => {
    return amount * rate;
};

export async function verifySignature(sig) {
    return sig.length > 0;
}
"""
    visitor = JSVisitor("client", "src/client.js", js_code)
    symbols, edges = visitor.parse()

    names = {s.name: s for s in symbols}
    assert "client" in names
    assert "PaymentClient" in names
    assert names["PaymentClient"].symbol_type == SymbolType.CLASS
    assert "processPayment" in names
    assert names["processPayment"].symbol_type == SymbolType.METHOD
    assert names["processPayment"].complexity > 1

    assert "calculateTax" in names
    assert names["calculateTax"].symbol_type == SymbolType.FUNCTION
    assert "amount" in names["calculateTax"].parameters

    assert "verifySignature" in names
    assert names["verifySignature"].symbol_type == SymbolType.FUNCTION

    # Check edges
    edge_types = {e.edge_type for e in edges}
    assert EdgeType.IMPORTS in edge_types
    assert EdgeType.DEFINES in edge_types
    assert EdgeType.INHERITS in edge_types
    assert EdgeType.CALLS in edge_types

    assert any(e.edge_type == EdgeType.IMPORTS and e.target == "./utils" for e in edges)
    assert any(e.edge_type == EdgeType.IMPORTS and e.target == "axios" for e in edges)
    assert any(e.edge_type == EdgeType.INHERITS and e.target == "BaseClient" for e in edges)
    assert any(e.edge_type == EdgeType.CALLS and "axios.post" in e.target for e in edges)


def test_treesitter_typescript_and_tsx():
    ts_code = """
import React, { useState } from 'react';
import { User } from '../types';

export interface UserProps {
    id: string;
    name: string;
}

export class UserService {
    getUser(id: string): User {
        return { id, name: "Admin" };
    }
}

export const UserCard = ({ id, name }: UserProps) => {
    return <div>{name}</div>;
};
"""
    visitor = JSVisitor("user_view", "src/UserView.tsx", ts_code)
    symbols, edges = visitor.parse()

    names = {s.name: s for s in symbols}
    assert "UserProps" in names
    assert names["UserProps"].symbol_type == SymbolType.INTERFACE
    assert "UserService" in names
    assert names["UserService"].symbol_type == SymbolType.CLASS
    assert "getUser" in names
    assert names["getUser"].symbol_type == SymbolType.METHOD
    assert "UserCard" in names
    assert names["UserCard"].symbol_type == SymbolType.FUNCTION

    assert any(e.edge_type == EdgeType.IMPORTS and e.target == "react" for e in edges)
    assert any(e.edge_type == EdgeType.IMPORTS and e.target == "../types" for e in edges)


def test_treesitter_cpp_arduino_ast_extraction():
    cpp_code = """
#include "sensor_config.h"
#include <WiFi.h>

struct SensorPacket {
    int sensorId;
    float reading;
};

class SensorManager : public BaseManager {
public:
    void init() {
        Serial.begin(115200);
    }
};

void setup() {
    Serial.println("Ready");
}

void loop() {
    delay(100);
}
"""
    visitor = CppVisitor("firmware", "esp32/firmware.ino", cpp_code)
    symbols, edges = visitor.parse()

    names = {s.name: s for s in symbols}
    assert "firmware" in names
    assert "SensorPacket" in names
    assert names["SensorPacket"].symbol_type == SymbolType.STRUCT
    assert "SensorManager" in names
    assert names["SensorManager"].symbol_type == SymbolType.CLASS
    assert "init" in names
    assert names["init"].symbol_type == SymbolType.METHOD
    assert "setup" in names
    assert names["setup"].symbol_type == SymbolType.FUNCTION
    assert "loop" in names
    assert names["loop"].symbol_type == SymbolType.FUNCTION

    edge_types = {e.edge_type for e in edges}
    assert EdgeType.INCLUDES in edge_types
    assert EdgeType.DEFINES in edge_types
    assert EdgeType.INHERITS in edge_types
    assert EdgeType.CALLS in edge_types

    assert any(e.edge_type == EdgeType.INCLUDES and e.target == "sensor_config.h" for e in edges)
    assert any(e.edge_type == EdgeType.INCLUDES and e.target == "WiFi.h" for e in edges)
    assert any(e.edge_type == EdgeType.INHERITS and e.target == "BaseManager" for e in edges)
    assert any(e.edge_type == EdgeType.CALLS and "Serial.begin" in e.target for e in edges)


def test_treesitter_go_ast_extraction():
    go_code = """
package main

import (
    "fmt"
    "net/http"
)

type Config struct {
    Port int
}

type Service interface {
    Run() error
}

func (c *Config) StartServer(host string) error {
    if host == "" {
        host = "localhost"
    }
    fmt.Println(host)
    return nil
}

func ProcessRequest(req *http.Request) {
    c := Config{}
    c.StartServer("localhost")
}
"""
    visitor = GoVisitor("server", "cmd/server.go", go_code)
    symbols, edges = visitor.parse()

    names = {s.name: s for s in symbols}
    assert "server" in names
    assert "Config" in names
    assert names["Config"].symbol_type == SymbolType.STRUCT
    assert "Service" in names
    assert names["Service"].symbol_type == SymbolType.INTERFACE
    assert "StartServer" in names
    assert names["StartServer"].symbol_type == SymbolType.METHOD
    assert names["StartServer"].complexity > 1
    assert "ProcessRequest" in names
    assert names["ProcessRequest"].symbol_type == SymbolType.FUNCTION

    edge_types = {e.edge_type for e in edges}
    assert EdgeType.IMPORTS in edge_types
    assert EdgeType.DEFINES in edge_types
    assert EdgeType.CALLS in edge_types

    assert any(e.edge_type == EdgeType.IMPORTS and e.target == "fmt" for e in edges)
    assert any(e.edge_type == EdgeType.IMPORTS and e.target == "net/http" for e in edges)
    assert any(e.edge_type == EdgeType.CALLS and "fmt.Println" in e.target for e in edges)


@pytest.mark.parametrize(
    "path, language", [("app.go", "go"), ("app.ts", "typescript"), ("app.ino", "arduino")]
)
def test_treesitter_failure_still_returns_the_module(monkeypatch, path, language):
    def fail_midway(self, root):
        self.define("partial", SymbolType.FUNCTION, 1, 1, "")
        raise RuntimeError("grammar broke")

    monkeypatch.setattr(TreeSitterVisitor, "_walk", fail_midway)
    symbols, edges = parse(path, "line one\nline two\n")

    assert list(symbols) == ["app"]
    assert symbols["app"].symbol_type == SymbolType.MODULE
    assert symbols["app"].language == language
    assert symbols["app"].line_end == 2
    assert "grammar broke" in symbols["app"].docstring
    assert edges == []


def test_treesitter_handles_code_nested_deeper_than_the_recursion_limit():
    symbols, edges = parse("min.js", "function big() { return " + "+".join(["f()"] * 3000) + "; }")
    assert "min.big" in symbols
    assert len([e for e in edges if e[2] == "f"]) == 3000


@pytest.mark.parametrize("path", ["bad.go", "bad.ts", "bad.cpp"])
@pytest.mark.parametrize("snippet", ["", "func () x() {}", "class {", "function (", "struct : {", "type", "import"])
def test_treesitter_survives_incomplete_code(path, snippet):
    symbols, _ = parse(path, snippet + "\n")
    assert symbols["bad"].docstring is None  # Parsed normally, not via the error path.
    assert all(s.name for s in symbols.values())


def test_js_require_adds_one_import_edge():
    _, edges = parse("a.js", "const axios = require('axios');\nrequire();\n")
    assert edges == [("a", EdgeType.IMPORTS, "axios")]


def test_js_immediately_invoked_function_is_not_a_call():
    _, edges = parse("a.js", "!function () { start(); }();")
    assert edges == [("a", EdgeType.CALLS, "start")]


def test_typescript_inheritance_and_abstract_classes():
    symbols, edges = parse(
        "a.ts",
        "abstract class Shape extends Base<number> implements Named { area() { return 0; } }\n"
        "class Circle extends geo.Shape {}\n",
    )
    assert symbols["a.Shape"].symbol_type == SymbolType.CLASS
    assert symbols["a.Shape.area"].symbol_type == SymbolType.METHOD
    assert ("a.Shape", EdgeType.INHERITS, "Base") in edges
    assert ("a.Circle", EdgeType.INHERITS, "geo.Shape") in edges


def test_cpp_struct_methods_and_inheritance():
    symbols, edges = parse("a.cpp", "struct Pump : Device { int run() { return start(); } };")
    assert symbols["a.Pump"].symbol_type == SymbolType.STRUCT
    assert symbols["a.Pump.run"].symbol_type == SymbolType.METHOD
    assert ("a.Pump", EdgeType.INHERITS, "Device") in edges
    assert ("a.Pump.run", EdgeType.CALLS, "start") in edges


def test_cpp_reference_return_types_and_pointer_parameters():
    symbols, _ = parse(
        "a.cpp",
        "Pump& Pump::self() { return *this; }\n"
        "int& at(int& index, char** names, char*) { return data[index]; }\n",
    )
    assert symbols["a.Pump.self"].symbol_type == SymbolType.METHOD
    assert symbols["a.at"].parameters == ["index", "names", "char"]


def test_go_switch_cases_count_towards_complexity():
    symbols, _ = parse(
        "a.go", "package a\nfunc F(x int) {\n switch x {\n case 1:\n case 2:\n default:\n }\n}\n"
    )
    assert symbols["a.F"].complexity == 3


def test_go_generic_receiver_belongs_to_its_type():
    symbols, _ = parse(
        "a.go",
        "package a\ntype Map[K comparable, V any] struct{}\n"
        "func (m *Map[K, V]) Get(key K) V { return m.data[key] }\n",
    )
    assert symbols["a.Map.Get"].symbol_type == SymbolType.METHOD


def test_go_records_every_parameter_of_a_shared_type():
    symbols, _ = parse("a.go", "package a\nfunc F(a, b int, rest ...string) {}\nfunc G(int, string) {}\n")
    assert symbols["a.F"].parameters == ["a", "b", "rest"]
    assert symbols["a.G"].parameters == ["int", "string"]


def calls(edges):
    return {(s, t.value, target) for s, t, target in edges if t in (EdgeType.CALLS, EdgeType.INSTANTIATES)}


def test_js_calls_start_from_the_enclosing_function():
    symbols, edges = parse(
        "a.js",
        """
boot();
function outer() { first(); function inner() { second(); } }
const arrow = async (x = third()) => fourth(x);
function* steps() { yield fifth(); }
class Job {
    constructor() { sixth(); }
    run() { items.each(() => seventh()); }
    onDone = () => eighth();
}
""",
    )
    assert calls(edges) == {
        ("a", "CALLS", "boot"),
        ("a.outer", "CALLS", "first"),
        ("a.outer.inner", "CALLS", "second"),
        ("a.arrow", "CALLS", "third"),
        ("a.arrow", "CALLS", "fourth"),
        ("a.steps", "CALLS", "fifth"),
        ("a.Job", "CALLS", "sixth"),
        ("a.Job.run", "CALLS", "items.each"),
        ("a.Job.run", "CALLS", "seventh"),
        ("a.Job.onDone", "CALLS", "eighth"),
    }
    assert symbols["a.steps"].symbol_type == SymbolType.FUNCTION
    assert symbols["a.Job.onDone"].symbol_type == SymbolType.METHOD


def test_js_new_instantiates_and_plain_calls_do_not():
    _, edges = parse("a.ts", "function f() { new Foo<string>(1); new geo.Point(); Foo.create(); new Error('x'); }")
    assert calls(edges) == {
        ("a.f", "INSTANTIATES", "Foo"),
        ("a.f", "INSTANTIATES", "geo.Point"),
        ("a.f", "CALLS", "Foo.create"),
    }


def test_js_this_resolves_to_the_class_that_defines_the_method():
    _, edges = parse(
        "src/a.js",
        """
import { Remote } from './remote';
class Base { save() {} }
class Child extends Base {
    load() {}
    run() {
        this.load();
        this.save();
        this.callback();
        this.db.query();
        const retry = () => this.load();
        function detached() { this.load(); }
    }
}
class Far extends Remote { run() { this.connect(); } }
""",
    )
    assert calls(edges) == {
        ("src.a.Child.run", "CALLS", "src.a.Child.load"),
        ("src.a.Child.run", "CALLS", "src.a.Base.save"),
        ("src.a.Child.run.retry", "CALLS", "src.a.Child.load"),
        ("src.a.Far.run", "CALLS", "src.remote.Remote.connect"),
    }


@pytest.mark.parametrize(
    "imports, call, target",
    [
        ("import { load } from './db';", "load()", "src.db.load"),
        ("import { load as l } from '../lib/db.js';", "l()", "lib.db.load"),
        ("import load from './db';", "load()", "src.db.load"),
        ("import db from './db';", "db.load()", "src.db.load"),
        ("import Db from './db';", "Db.open()", "src.db.Db.open"),
        ("import * as Db from './db';", "Db.load()", "src.db.load"),
        ("import { map } from './db';", "map()", "src.db.map"),
        ("import { load } from '@/lib/db';", "load()", "lib.db.load"),
        ("const db = require('./db');", "db.load()", "src.db.load"),
        ("const { load, save: s } = require('./db');", "s()", "src.db.save"),
        ("import axios from 'axios';", "axios.get()", "axios.get"),
        ("import { load } from '../../outside';", "load()", "load"),
    ],
)
def test_js_calls_on_imported_names(imports, call, target):
    _, edges = parse("src/a.js", f"{imports}\nfunction go() {{ {call}; }}\n")
    assert calls(edges) == {("src.a.go", "CALLS", target)}


def test_only_real_test_paths_mark_functions_as_tests():
    assert parse("src/latest.js", "function f() {}")[0]["src.latest.f"].symbol_type == SymbolType.FUNCTION
    assert parse("src/__tests__/a.js", "function f() {}")[0]["src.__tests__.a.f"].symbol_type == SymbolType.TEST


def test_js_impact_crosses_files(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.js").write_text(
        "import { charge as pay, Ledger } from './b';\n"
        "export function checkout(total) { return pay(total); }\n"
        "export function audit() { return new Ledger(); }\n"
        "export function unrelated() { return 1; }\n"
    )
    (tmp_path / "src" / "b.js").write_text(
        "export function charge(total) { return total; }\nexport class Ledger {}\n"
    )
    doctor = CodebaseDoctor(repo_path=str(tmp_path))
    doctor.scan()

    graph = doctor.graph.graph
    assert graph.edges["src.a.checkout", "src.b.charge"]["edge_type"] == "CALLS"
    assert graph.edges["src.a.audit", "src.b.Ledger"]["edge_type"] == "INSTANTIATES"
    assert [name for name, _, _ in doctor.graph.get_upstream_dependents("src.b.charge")] == ["src.a.checkout"]

    report = doctor.analyze_change("src/b.js")
    assert report.affected_files == ["src/a.js"]
    components = {c.symbol_name for c in report.affected_components}
    assert {"checkout", "audit"} <= components
    assert "unrelated" not in components
