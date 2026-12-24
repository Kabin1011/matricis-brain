//! Facts of one source file: what it is, which names it defines and which files it imports.
//!
//! A fact comes only from the text of the file. `resolve` then finds the imported files in the file
//! list of one commit. Imports are read for JavaScript, TypeScript, Python and Rust.

use crate::router::{
    file_name, is_word, normpath, parent_dir, suffix_of, JS_EXT, JS_INDEX_SUFFIXES,
};
use std::collections::{BTreeMap, BTreeSet, HashMap};

const MAX_ABOUT_CHARS: usize = 160;

/// One import, as the text of the file gives it.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub enum Import {
    /// JavaScript path (`./x`, `../x`, `@/x`, `~/x`) or package (`@org/name/x`).
    Js(String),
    /// Python module, and the names after `import` in a `from` line.
    Python(String, Vec<String>),
    /// Rust path: the first two names, for example `crate::store` or `matricis_core::router`.
    Rust(String, String),
    /// Rust `mod name;`.
    RustMod(String),
    /// Rust `include_str!` or `include_bytes!` with a relative path.
    Include(String),
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Facts {
    /// The first sentence that the file says about itself. Empty if there is none.
    pub about: String,
    /// Names of functions, types and classes.
    pub names: BTreeSet<String>,
    pub imports: BTreeSet<Import>,
    /// Package name, only for `Cargo.toml` and `package.json`.
    pub package: Option<String>,
}

/// Return true if `read` can find a fact in a file with this path.
pub fn is_readable(path: &str) -> bool {
    let name = file_name(path);
    let suffix = suffix_of(name);
    JS_EXT.contains(&suffix.as_str())
        || matches!(
            suffix.as_str(),
            ".rs" | ".py" | ".go" | ".cs" | ".md" | ".html"
        )
        || matches!(name, "Cargo.toml" | "package.json" | "pyproject.toml")
}

/// Read the facts of one file.
pub fn read(path: &str, text: &str) -> Facts {
    let name = file_name(path);
    let suffix = suffix_of(name);
    let is_js = JS_EXT.contains(&suffix.as_str());
    let mut facts = Facts {
        about: shorten(&about(name, &suffix, is_js, text)),
        names: text
            .lines()
            .filter_map(|line| defined_name(&suffix, is_js, line))
            .map(str::to_owned)
            .collect(),
        ..Facts::default()
    };
    match suffix.as_str() {
        ".rs" => facts.imports = rust_imports(text),
        ".py" => facts.imports = python_imports(text),
        _ if is_js => {
            facts.imports = js_imports(text);
        }
        _ => {}
    }
    facts.package = match name {
        "Cargo.toml" => toml_value(text, "name"),
        "package.json" => json_value(text, "name"),
        _ => None,
    };
    facts
}

// ---------------------------------------------------------------------------------------------
// What a file is
// ---------------------------------------------------------------------------------------------

fn about(name: &str, suffix: &str, is_js: bool, text: &str) -> String {
    match name {
        "Cargo.toml" | "pyproject.toml" => {
            return toml_value(text, "description").unwrap_or_default()
        }
        "package.json" => return json_value(text, "description").unwrap_or_default(),
        _ => {}
    }
    match suffix {
        ".rs" => paragraph(
            text.lines()
                .skip_while(|line| line.trim().is_empty())
                .map_while(|line| line.trim_start().strip_prefix("//!")),
        ),
        ".py" => python_docstring(text),
        ".md" => text
            .lines()
            .find_map(|line| line.strip_prefix("# "))
            .unwrap_or_default()
            .to_owned(),
        ".html" => between(text, "<title>", "</title>")
            .unwrap_or_default()
            .to_owned(),
        _ if is_js => js_comment(text),
        _ => String::new(),
    }
}

/// Join the lines up to the first empty line.
fn paragraph<'a>(lines: impl Iterator<Item = &'a str>) -> String {
    lines
        .map(str::trim)
        .take_while(|line| !line.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

fn python_docstring(text: &str) -> String {
    let mut rest = text.trim_start_matches('\u{feff}').trim_start();
    while rest.starts_with('#') {
        rest = rest
            .split_once('\n')
            .map_or("", |(_, tail)| tail)
            .trim_start();
    }
    for quote in ["\"\"\"", "'''"] {
        if let Some(body) = rest.strip_prefix(quote) {
            let body = body.split(quote).next().unwrap_or_default();
            return paragraph(body.trim_start().lines());
        }
    }
    String::new()
}

/// The block comment at the start of the file. A comment for a tool or a license is no description.
fn js_comment(text: &str) -> String {
    let text = text.trim_start_matches('\u{feff}').trim_start();
    let Some(body) = text.strip_prefix("/*") else {
        return String::new();
    };
    let body = body.split("*/").next().unwrap_or_default();
    let lines = body
        .lines()
        .map(|line| line.trim().trim_start_matches('*').trim());
    let comment = paragraph(lines.skip_while(|line| line.is_empty()));
    let lower = comment.to_lowercase();
    let other = ["eslint", "@", "prettier", "global", "copyright", "license"];
    if other.iter().any(|word| lower.starts_with(word)) {
        return String::new();
    }
    comment
}

fn between<'a>(text: &'a str, start: &str, end: &str) -> Option<&'a str> {
    let from = text.find(start)? + start.len();
    let length = text[from..].find(end)?;
    Some(text[from..from + length].trim())
}

fn json_value(text: &str, key: &str) -> Option<String> {
    let value: serde_json::Value = serde_json::from_str(text).ok()?;
    Some(value.get(key)?.as_str()?.to_owned())
}

/// Return the first `key = "value"` line of a TOML file.
fn toml_value(text: &str, key: &str) -> Option<String> {
    text.lines().find_map(|line| {
        let value = line.trim().strip_prefix(key)?.trim_start();
        let value = value.strip_prefix('=')?.trim_start().strip_prefix('"')?;
        Some(value.split('"').next()?.to_owned())
    })
}

/// Keep the first sentence, and cut it at a word.
fn shorten(text: &str) -> String {
    let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
    let end = text.find(". ").map_or(text.len(), |index| index + 1);
    let sentence = &text[..end];
    if sentence.chars().count() <= MAX_ABOUT_CHARS {
        return sentence.to_owned();
    }
    let cut: String = sentence.chars().take(MAX_ABOUT_CHARS).collect();
    let cut = cut.rsplit_once(' ').map_or(cut.as_str(), |(head, _)| head);
    format!("{cut}...")
}

/// Return the function, type or class that a line starts to define.
///
/// The router has a similar scan, but it drops short names. Here a missing name is an error.
fn defined_name<'a>(suffix: &str, is_js: bool, line: &'a str) -> Option<&'a str> {
    let keywords: &[&str] = match suffix {
        ".rs" => &["fn", "struct", "enum", "trait", "type"],
        ".py" => &["def", "class"],
        ".go" => &["func", "type"],
        ".cs" => &["class", "interface", "record", "struct", "enum"],
        _ if is_js => &["function", "class", "interface", "type", "enum"],
        _ => return None,
    };
    const MODIFIERS: &[&str] = &[
        "pub",
        "pub(crate)",
        "pub(super)",
        "async",
        "const",
        "unsafe",
        "export",
        "default",
        "declare",
        "abstract",
        "public",
        "private",
        "internal",
        "protected",
        "static",
        "sealed",
        "partial",
    ];
    let mut rest = line.trim_start();
    let word = |text: &'a str| text.split(char::is_whitespace).next().unwrap_or_default();
    let mut after_const = false;
    while MODIFIERS.contains(&word(rest)) {
        after_const = word(rest) == "const";
        rest = rest[word(rest).len()..].trim_start();
    }
    // The first name character. `function*` and a Go receiver `func (s *T)` stand before the name.
    let name = |text: &'a str| {
        let text = text.trim_start_matches(['*', ' ']);
        let text = match text.strip_prefix('(') {
            Some(receiver) => receiver.split_once(')')?.1.trim_start(),
            None => text,
        };
        let end = text.find(|c| !is_word(c) && c != '$').unwrap_or(text.len());
        (end > 0).then_some(&text[..end])
    };
    let first = word(rest).trim_end_matches('*');
    if keywords.contains(&first) {
        return name(&rest[first.len()..]);
    }
    // `const name = (...) => ...` at the start of a line is a function too.
    let is_function = is_js
        && after_const
        && !line.starts_with(char::is_whitespace)
        && (line.contains("=>") || line.contains("= function") || line.contains("= async"));
    is_function.then(|| name(rest)).flatten()
}

// ---------------------------------------------------------------------------------------------
// Imports in the text
// ---------------------------------------------------------------------------------------------

/// Find the text after `from`, `import`, `import(` and `require(`.
fn js_imports(text: &str) -> BTreeSet<Import> {
    let mut imports = BTreeSet::new();
    for (index, quote) in text.match_indices(['"', '\'']) {
        let before = text[..index].trim_end();
        let is_import = ["from", "import", "import(", "require("]
            .iter()
            .any(|word| {
                before
                    .strip_suffix(word)
                    .is_some_and(|head| !head.ends_with(is_word))
            });
        let rest = &text[index + 1..];
        let spec = rest.split(quote).next().unwrap_or_default();
        if is_import && !spec.is_empty() && !spec.contains(['\n', ' ']) {
            imports.insert(Import::Js(spec.to_owned()));
        }
    }
    imports
}

fn python_imports(text: &str) -> BTreeSet<Import> {
    let mut imports = BTreeSet::new();
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or_default().trim();
        if let Some(rest) = line.strip_prefix("from ") {
            let Some((module, names)) = rest.split_once(" import") else {
                continue;
            };
            let names = names
                .split(',')
                .filter_map(|name| name.trim_matches([' ', '(', ')']).split(' ').next())
                .filter(|name| !name.is_empty())
                .map(str::to_owned)
                .collect();
            imports.insert(Import::Python(module.trim().to_owned(), names));
        } else if let Some(rest) = line.strip_prefix("import ") {
            for module in rest.split(',') {
                if let Some(module) = module.split_whitespace().next() {
                    imports.insert(Import::Python(module.to_owned(), Vec::new()));
                }
            }
        }
    }
    imports
}

/// Find `a::b` and `a::{b, c::d}` paths, `mod x;` lines and included files.
fn rust_imports(text: &str) -> BTreeSet<Import> {
    let mut imports = BTreeSet::new();
    let code: String = text
        .lines()
        .filter(|line| !line.trim_start().starts_with("//"))
        .flat_map(|line| [line, "\n"])
        .collect();
    for line in code.lines() {
        let line = line.trim();
        let line = line.strip_prefix("pub ").unwrap_or(line);
        if let Some(name) = line
            .strip_prefix("mod ")
            .and_then(|rest| rest.strip_suffix(';'))
        {
            imports.insert(Import::RustMod(name.trim().to_owned()));
        }
    }
    for start in ["include_str!(\"", "include_bytes!(\""] {
        for (index, _) in code.match_indices(start) {
            let rest = &code[index + start.len()..];
            if let Some(path) = rest.split('"').next() {
                imports.insert(Import::Include(path.to_owned()));
            }
        }
    }
    for (index, _) in code.match_indices("::") {
        let head = &code[..index];
        let from = head
            .char_indices()
            .rev()
            .take_while(|(_, c)| is_word(*c))
            .last()
            .map_or(index, |(at, _)| at);
        let first = &head[from..];
        let is_start = !head[..from].ends_with(':');
        if !is_start || !first.starts_with(|c: char| c.is_ascii_lowercase()) {
            continue;
        }
        for second in path_names(&code[index + 2..]) {
            imports.insert(Import::Rust(first.to_owned(), second));
        }
    }
    imports
}

/// Return the next name of a path, or each first name of a `{...}` group.
fn path_names(rest: &str) -> Vec<String> {
    let word = |text: &str| -> String { text.chars().take_while(|c| is_word(*c)).collect() };
    let Some(group) = rest.strip_prefix('{') else {
        return vec![word(rest)];
    };
    let mut names = Vec::new();
    let mut depth = 0;
    let mut at_name = true;
    for (index, c) in group.char_indices() {
        match c {
            '{' => depth += 1,
            '}' if depth == 0 => break,
            '}' => depth -= 1,
            ',' if depth == 0 => at_name = true,
            c if at_name && is_word(c) => {
                names.push(word(&group[index..]));
                at_name = false;
            }
            _ => {}
        }
    }
    names
}

// ---------------------------------------------------------------------------------------------
// Imports to files
// ---------------------------------------------------------------------------------------------

/// The files of one commit, for the search of imported files.
pub struct FileSet<'a> {
    files: BTreeMap<&'a str, ()>,
    /// Rust crate name to its folder.
    crates: HashMap<String, &'a str>,
    /// Name in a `package.json` to its folder.
    packages: HashMap<&'a str, &'a str>,
}

impl<'a> FileSet<'a> {
    pub fn new(files: impl Iterator<Item = (&'a str, Option<&'a Facts>)>) -> Self {
        let mut set = Self {
            files: BTreeMap::new(),
            crates: HashMap::new(),
            packages: HashMap::new(),
        };
        for (path, facts) in files {
            set.files.insert(path, ());
            if let Some(package) = facts.and_then(|facts| facts.package.as_ref()) {
                if file_name(path) == "Cargo.toml" {
                    set.crates
                        .insert(package.replace('-', "_"), parent_dir(path));
                } else {
                    set.packages.insert(package, parent_dir(path));
                }
            }
        }
        set
    }

    fn first(&self, candidates: impl IntoIterator<Item = String>) -> Option<&'a str> {
        candidates.into_iter().find_map(|path| {
            self.files
                .get_key_value(normpath(&path).as_str())
                .map(|(path, ())| *path)
        })
    }

    /// Return the file that an import of `path` names, or `None` for an external package.
    pub fn resolve(&self, path: &str, import: &Import) -> Option<&'a str> {
        let folder = parent_dir(path);
        let found = match import {
            Import::Js(spec) => self.js(path, folder, spec),
            Import::Python(module, names) => self.python(folder, module, names),
            Import::Include(target) => self.first([format!("{folder}/{target}")]),
            Import::RustMod(name) => {
                let stem = file_name(path).trim_end_matches(".rs");
                self.first(
                    [folder.to_owned(), format!("{folder}/{stem}")]
                        .iter()
                        .flat_map(|base| rust_files(base, name)),
                )
            }
            Import::Rust(first, second) => self.rust(path, folder, first, second),
        };
        found.filter(|target| *target != path)
    }

    fn js(&self, path: &str, folder: &str, spec: &str) -> Option<&'a str> {
        let alias = spec.strip_prefix("@/").or(spec.strip_prefix("~/"));
        let base = if let Some(rest) = alias {
            // Alias "@/x" or "~/x" means "<package root>/src/x".
            let root = path.find("src/").map_or("", |index| &path[..index]);
            format!("{root}src/{rest}")
        } else if spec.starts_with('.') {
            format!("{folder}/{spec}")
        } else {
            return self.js_package(spec);
        };
        self.js_file(base)
    }

    /// Find a package of the same repository: `name` or `@org/name`, and an optional path in it.
    fn js_package(&self, spec: &str) -> Option<&'a str> {
        let parts = if spec.starts_with('@') { 2 } else { 1 };
        let end = spec.match_indices('/').nth(parts - 1).map(|(at, _)| at);
        let folder = self.packages.get(&spec[..end.unwrap_or(spec.len())])?;
        let inner = end.map_or("", |at| &spec[at + 1..]);
        ["src/", ""]
            .iter()
            .filter(|_| !inner.is_empty())
            .find_map(|source| self.js_file(format!("{folder}/{source}{inner}")))
            .or_else(|| self.js_file(format!("{folder}/src")))
            .or_else(|| self.js_file(folder.to_string()))
            .or_else(|| self.first([format!("{folder}/package.json")]))
    }

    fn js_file(&self, base: String) -> Option<&'a str> {
        // TypeScript with ES modules writes "./x.js" for the file "x.ts".
        let typed = base
            .strip_suffix(".js")
            .into_iter()
            .flat_map(|stem| [format!("{stem}.ts"), format!("{stem}.tsx")])
            .collect::<Vec<_>>();
        let indexes = JS_INDEX_SUFFIXES
            .iter()
            .chain(&["/index.tsx", ".vue", ".svelte"])
            .map(|suffix| format!("{base}{suffix}"))
            .collect::<Vec<_>>();
        self.first([base].into_iter().chain(typed).chain(indexes))
    }

    fn python(&self, folder: &str, module: &str, names: &[String]) -> Option<&'a str> {
        let dots = module.chars().take_while(|c| *c == '.').count();
        let inner = module[dots..].replace('.', "/");
        let mut bases = Vec::new();
        if dots > 0 {
            bases.push(format!("{folder}{}", "/..".repeat(dots - 1)));
        } else {
            // The folder of a script is the first import folder. Then try each parent folder.
            let mut base = folder;
            while base != "." {
                bases.push(base.to_owned());
                base = parent_dir(base);
            }
            bases.push(".".to_owned());
        }
        bases.iter().find_map(|base| {
            let submodules = names.iter().map(|name| format!("{base}/{inner}/{name}.py"));
            let own = [
                format!("{base}/{inner}.py"),
                format!("{base}/{inner}/__init__.py"),
            ];
            self.first(submodules.chain(own))
        })
    }

    fn rust(&self, path: &str, folder: &str, first: &str, second: &str) -> Option<&'a str> {
        match first {
            "self" => None,
            "super" => {
                let base = match file_name(path) {
                    "mod.rs" => parent_dir(folder),
                    _ => folder,
                };
                self.first(rust_files(base, second))
            }
            "crate" => {
                let root = path.rfind("/src/").map(|index| &path[..index + 4]);
                self.first(rust_files(root.unwrap_or(folder), second))
            }
            name => {
                let base = format!("{}/src", self.crates.get(name)?);
                let own = [format!("{base}/lib.rs"), format!("{base}/main.rs")];
                self.first(rust_files(&base, second).into_iter().chain(own))
            }
        }
    }
}

fn rust_files(base: &str, name: &str) -> [String; 2] {
    [format!("{base}/{name}.rs"), format!("{base}/{name}/mod.rs")]
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Return the files that `path` imports, in a repository with the given files.
    fn targets(path: &str, files: &[(&str, &str)]) -> Vec<String> {
        let facts: Vec<(&str, Facts)> = files.iter().map(|(p, text)| (*p, read(p, text))).collect();
        let set = FileSet::new(facts.iter().map(|(p, f)| (*p, Some(f))));
        let own = &facts.iter().find(|(p, _)| *p == path).unwrap().1;
        let found: BTreeSet<&str> = own
            .imports
            .iter()
            .filter_map(|import| set.resolve(path, import))
            .collect();
        found.into_iter().map(str::to_owned).collect()
    }

    #[test]
    fn rust_paths_give_files_in_the_same_and_in_other_crates() {
        let files = [
            ("a/Cargo.toml", "[package]\nname = \"my-app\"\n"),
            (
                "a/src/lib.rs",
                "pub mod store;\nuse crate::{net::Client, store};\n// use crate::unused;\nuse my_core::router;\nstatic P: &str = include_str!(\"../ui/page.html\");\nuse std::fs;\n",
            ),
            ("a/src/main.rs", "fn main() { my_app::run(); }\n"),
            ("a/src/store.rs", ""),
            ("a/src/unused.rs", ""),
            ("a/src/net/mod.rs", "use super::store;\n"),
            ("a/ui/page.html", ""),
            ("b/Cargo.toml", "[package]\nname = \"my-core\"\n"),
            ("b/src/router.rs", ""),
        ];
        assert_eq!(
            targets("a/src/lib.rs", &files),
            [
                "a/src/net/mod.rs",
                "a/src/store.rs",
                "a/ui/page.html",
                "b/src/router.rs"
            ]
        );
        assert_eq!(targets("a/src/main.rs", &files), ["a/src/lib.rs"]);
        assert_eq!(targets("a/src/net/mod.rs", &files), ["a/src/store.rs"]);
    }

    #[test]
    fn python_imports_give_scripts_and_packages() {
        let files = [
            (
                "tool/main.py",
                "import json, cards\nfrom store import Store  # comment\nfrom pkg import one, two\n",
            ),
            ("tool/cards.py", ""),
            ("tool/store.py", ""),
            ("pkg/__init__.py", ""),
            ("pkg/one.py", "from . import two\nfrom .sub.deep import x\n"),
            ("pkg/two.py", ""),
            ("pkg/sub/deep.py", ""),
        ];
        assert_eq!(
            targets("tool/main.py", &files),
            ["pkg/one.py", "tool/cards.py", "tool/store.py"]
        );
        assert_eq!(
            targets("pkg/one.py", &files),
            ["pkg/sub/deep.py", "pkg/two.py"]
        );
    }

    #[test]
    fn js_imports_give_typescript_files_indexes_and_the_alias() {
        let files = [
            (
                "web/src/app.tsx",
                "import a from './a';\nimport { b } from \"@/lib\";\nimport c from './c.js';\nimport React from 'react';\nimport { m } from '@org/math';\nimport { v } from '@org/math/vector';\n",
            ),
            ("lib/math/package.json", "{\"name\": \"@org/math\"}"),
            ("lib/math/src/index.ts", ""),
            ("lib/math/src/vector.ts", ""),
            ("web/src/a.tsx", ""),
            ("web/src/lib/index.ts", ""),
            ("web/src/c.ts", ""),
        ];
        assert_eq!(
            targets("web/src/app.tsx", &files),
            [
                "lib/math/src/index.ts",
                "lib/math/src/vector.ts",
                "web/src/a.tsx",
                "web/src/c.ts",
                "web/src/lib/index.ts"
            ]
        );
    }

    #[test]
    fn names_include_short_names_and_methods() {
        for (path, text, names) in [
            (
                "a.rs",
                "pub(crate) async fn go() {}\nstruct T;\nlet type_x = 1;\n",
                "T go",
            ),
            (
                "a.py",
                "class A(B):\n    def run(self):\n        define = 1\n",
                "A run",
            ),
            (
                "a.ts",
                "export default function* f() {}\nexport const g = () => 1;\nconst n = 5;\n  const inner = () => 2;\n",
                "f g",
            ),
            ("a.go", "func (s *Store) Get() {}\ntype Key int\n", "Get Key"),
        ] {
            let found: Vec<String> = read(path, text).names.into_iter().collect();
            assert_eq!(found.join(" "), names, "{path}");
        }
    }

    #[test]
    fn a_file_says_what_it_is() {
        for (path, text, about) in [
            (
                "a.rs",
                "//! HTTP layer. More text.\n//!\n//! Next.\n",
                "HTTP layer.",
            ),
            (
                "a.py",
                "#!/usr/bin/env python\n\"\"\"Read the\nchat.\n\nMore.\"\"\"\n",
                "Read the chat.",
            ),
            ("a.md", "text\n# Title\n", "Title"),
            (
                "a.ts",
                "/**\n * Client of the API.\n */\n",
                "Client of the API.",
            ),
            ("b.ts", "/* eslint-disable */\n", ""),
            ("c.ts", "// place here\nconst a = 1;\n", ""),
            ("package.json", "{\"description\": \"Web app\"}", "Web app"),
            ("a.go", "package a\n", ""),
        ] {
            assert_eq!(read(path, text).about, about, "{path}");
        }
    }
}
