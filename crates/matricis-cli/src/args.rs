//! Parse the command line. The parser is small and has no dependencies.

/// A parsed command.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Command {
    Help,
    Version,
    Status,
    Route {
        query: String,
        repo: Option<String>,
        k: Option<u32>,
    },
    Index {
        repos: Vec<String>,
    },
    Summarize {
        repos: Vec<String>,
        dry_run: bool,
        jobs: usize,
    },
    ImportBehaviour {
        path: String,
    },
    Ui {
        print_url: bool,
    },
    DaemonStart,
    DaemonStop,
    DaemonStatus,
    Install {
        dry_run: bool,
        /// Stop the bot also when it works on a task.
        force: bool,
    },
    Uninstall {
        dry_run: bool,
    },
    Mcp,
}

/// Text for `matricis --help`.
pub const USAGE: &str = "\
matricis: command line tool for the Matricis daemon

Usage:
  matricis status                          Show live sessions and claims.
  matricis route <query...> [--repo <path>] [--k N]
                                           Show the best folders for a query.
  matricis index <repo path...>            Index one or more git repos.
  matricis summarize <repo path...> [--dry-run] [--jobs N]
                                           Generate behaviour text for units.
  matricis import-behaviour <jsonl>         Import behaviour text from JSONL.
  matricis ui [--print-url]                Open the local dashboard.
  matricis daemon start|stop|status        Control the daemon (matricisd).
  matricis install [--dry-run] [--force]   Install this version and start it. MatricisSetup.exe does this.
  matricis uninstall [--dry-run]           Remove the hooks and the autostart entry.
  matricis mcp                             Run the MCP server on stdio (tool matricis_route).
  matricis --help | --version

Exit codes: 0 = done, 1 = failed or daemon off, 2 = wrong arguments.
";

fn take_value(
    args: &[String],
    index: &mut usize,
    inline: Option<&str>,
    flag: &str,
) -> Result<String, String> {
    if let Some(value) = inline {
        return Ok(value.to_owned());
    }
    *index += 1;
    match args.get(*index) {
        Some(value) => Ok(value.clone()),
        None => Err(format!("The option {flag} needs a value.")),
    }
}

fn parse_route(args: &[String]) -> Result<Command, String> {
    let mut words: Vec<&str> = Vec::new();
    let mut repo = None;
    let mut k = None;
    let mut only_words = false;
    let mut index = 0;
    while index < args.len() {
        let arg = args[index].as_str();
        if only_words || !arg.starts_with("--") {
            words.push(arg);
        } else if arg == "--" {
            only_words = true;
        } else {
            let (flag, inline) = match arg.split_once('=') {
                Some((flag, value)) => (flag, Some(value)),
                None => (arg, None),
            };
            match flag {
                "--repo" => repo = Some(take_value(args, &mut index, inline, flag)?),
                "--k" => {
                    let text = take_value(args, &mut index, inline, flag)?;
                    match text.parse::<u32>() {
                        Ok(value) if (1..=10).contains(&value) => k = Some(value),
                        _ => return Err("The value of --k must be a number from 1 to 10.".into()),
                    }
                }
                _ => return Err(format!("Unknown option for route: {arg}")),
            }
        }
        index += 1;
    }
    let query = words.join(" ");
    if query.trim().is_empty() {
        return Err("The route command needs a query. Example: matricis route login form".into());
    }
    Ok(Command::Route { query, repo, k })
}

/// Read arguments that are flags only. Return for each known flag if it is present.
fn parse_flags<const N: usize>(
    args: &[String],
    command: &str,
    known: [&str; N],
) -> Result<[bool; N], String> {
    if let Some(other) = args.iter().find(|arg| !known.contains(&arg.as_str())) {
        return Err(format!("Unknown argument for {command}: {other}"));
    }
    Ok(known.map(|flag| args.iter().any(|arg| arg == flag)))
}

fn parse_summarize(args: &[String]) -> Result<Command, String> {
    let mut repos = Vec::new();
    let mut dry_run = false;
    let mut jobs = 4;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--dry-run" => dry_run = true,
            "--jobs" => {
                index += 1;
                jobs = args
                    .get(index)
                    .ok_or("The option --jobs needs a value.")?
                    .parse()
                    .map_err(|_| "The option --jobs must be a positive number.".to_owned())?;
                if jobs == 0 {
                    return Err("The option --jobs must be a positive number.".into());
                }
            }
            value if value.starts_with("--jobs=") => {
                jobs = value[7..]
                    .parse()
                    .map_err(|_| "The option --jobs must be a positive number.".to_owned())?;
                if jobs == 0 {
                    return Err("The option --jobs must be a positive number.".into());
                }
            }
            value if value.starts_with("--") => {
                return Err(format!("Unknown option for summarize: {value}"))
            }
            value => repos.push(value.to_owned()),
        }
        index += 1;
    }
    if repos.is_empty() {
        return Err("The summarize command needs at least one repo path.".into());
    }
    Ok(Command::Summarize {
        repos,
        dry_run,
        jobs,
    })
}

/// Parse the arguments after the program name.
pub fn parse(args: &[String]) -> Result<Command, String> {
    let Some(first) = args.first() else {
        return Ok(Command::Help);
    };
    let rest = &args[1..];
    match first.as_str() {
        "-h" | "--help" | "help" => Ok(Command::Help),
        "-V" | "--version" | "version" => Ok(Command::Version),
        "status" if rest.is_empty() => Ok(Command::Status),
        "mcp" if rest.is_empty() => Ok(Command::Mcp),
        "mcp" => Err("The mcp command takes no arguments.".into()),
        "status" => Err("The status command takes no arguments.".into()),
        "route" => parse_route(rest),
        "index" => {
            if rest.is_empty() {
                return Err("The index command needs at least one repo path.".into());
            }
            if let Some(flag) = rest.iter().find(|a| a.starts_with("--")) {
                return Err(format!("Unknown option for index: {flag}"));
            }
            Ok(Command::Index {
                repos: rest.to_vec(),
            })
        }
        "summarize" => parse_summarize(rest),
        "import-behaviour" => match rest {
            [path] => Ok(Command::ImportBehaviour { path: path.clone() }),
            _ => Err("Use: matricis import-behaviour <jsonl>".into()),
        },
        "ui" => {
            let mut print_url = false;
            for arg in rest {
                if arg == "--print-url" {
                    print_url = true;
                } else {
                    return Err(format!("Unknown option for ui: {arg}"));
                }
            }
            Ok(Command::Ui { print_url })
        }
        "daemon" => match rest {
            [word] if word == "start" => Ok(Command::DaemonStart),
            [word] if word == "stop" => Ok(Command::DaemonStop),
            [word] if word == "status" => Ok(Command::DaemonStatus),
            _ => Err("Use: matricis daemon start|stop|status".into()),
        },
        "install" => {
            let [dry_run, force] = parse_flags(rest, "install", ["--dry-run", "--force"])?;
            Ok(Command::Install { dry_run, force })
        }
        "uninstall" => {
            let [dry_run] = parse_flags(rest, "uninstall", ["--dry-run"])?;
            Ok(Command::Uninstall { dry_run })
        }
        other => Err(format!("Unknown command: {other}. Run: matricis --help")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(items: &[&str]) -> Result<Command, String> {
        let args: Vec<String> = items.iter().map(|s| s.to_string()).collect();
        parse(&args)
    }

    #[test]
    fn no_arguments_gives_help() {
        assert_eq!(p(&[]), Ok(Command::Help));
        assert_eq!(p(&["--help"]), Ok(Command::Help));
        assert_eq!(p(&["--version"]), Ok(Command::Version));
    }

    #[test]
    fn route_joins_words_and_reads_flags() {
        assert_eq!(
            p(&["route", "login", "form", "--repo", "C:\\r", "--k", "3"]),
            Ok(Command::Route {
                query: "login form".into(),
                repo: Some("C:\\r".into()),
                k: Some(3)
            })
        );
        assert_eq!(
            p(&["route", "--k=2", "a", "--", "--odd"]),
            Ok(Command::Route {
                query: "a --odd".into(),
                repo: None,
                k: Some(2)
            })
        );
    }

    #[test]
    fn route_rejects_bad_input() {
        assert!(p(&["route"]).is_err());
        assert!(p(&["route", "a", "--k", "0"]).is_err());
        assert!(p(&["route", "a", "--k", "11"]).is_err());
        assert!(p(&["route", "a", "--k"]).is_err());
        assert!(p(&["route", "a", "--bad"]).is_err());
    }

    #[test]
    fn daemon_and_install_commands() {
        assert_eq!(p(&["daemon", "start"]), Ok(Command::DaemonStart));
        assert_eq!(p(&["daemon", "stop"]), Ok(Command::DaemonStop));
        assert_eq!(p(&["daemon", "status"]), Ok(Command::DaemonStatus));
        assert!(p(&["daemon"]).is_err());
        assert!(p(&["daemon", "x"]).is_err());
        assert_eq!(
            p(&["install", "--dry-run"]),
            Ok(Command::Install {
                dry_run: true,
                force: false
            })
        );
        assert_eq!(p(&["uninstall"]), Ok(Command::Uninstall { dry_run: false }));
        assert!(p(&["install", "--forced"]).is_err());
        assert!(p(&["uninstall", "--force"]).is_err());
        assert_eq!(p(&["ui"]), Ok(Command::Ui { print_url: false }));
        assert_eq!(
            p(&["ui", "--print-url"]),
            Ok(Command::Ui { print_url: true })
        );
    }

    #[test]
    fn index_needs_paths() {
        assert!(p(&["index"]).is_err());
        assert_eq!(
            p(&["index", "a", "b"]),
            Ok(Command::Index {
                repos: vec!["a".into(), "b".into()]
            })
        );
        assert!(p(&["index", "--x"]).is_err());
        assert!(p(&["status", "x"]).is_err());
        assert_eq!(
            p(&["summarize", "repo", "--dry-run", "--jobs", "2"]),
            Ok(Command::Summarize {
                repos: vec!["repo".into()],
                dry_run: true,
                jobs: 2
            })
        );
        assert_eq!(
            p(&["import-behaviour", "cache.jsonl"]),
            Ok(Command::ImportBehaviour {
                path: "cache.jsonl".into()
            })
        );
        assert!(p(&["bogus"]).is_err());
    }
}
