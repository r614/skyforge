//! Exercise real Git checkouts and Cargo binaries. No mocked compiler.
use std::{
    env, fs, io,
    net::TcpListener,
    path::{Path, PathBuf},
    process::{Command, Output},
};

pub struct Fixture {
    bin: PathBuf,
    root: PathBuf,
    pub trees: Vec<PathBuf>,
    port: String,
}
pub fn git(cwd: &Path, args: &[&str]) -> io::Result<String> {
    let mut cmd = Command::new("git");
    // Never let a parent hook redirect fixture commits to the user's index.
    for name in [
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
    ] {
        cmd.env_remove(name);
    }
    checked(
        cmd.current_dir(cwd)
            .args(["-c", "core.hooksPath=", "-c", "core.autocrlf=false"])
            .args(args)
            .output()?,
    )
}

pub fn checked(out: Output) -> io::Result<String> {
    let msg = format!(
        "{}\n{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    if out.status.success() {
        Ok(msg)
    } else {
        Err(io::Error::other(msg))
    }
}

impl Fixture {
    pub fn create(bin: PathBuf, modules: usize, agents: usize) -> io::Result<Self> {
        let port = TcpListener::bind(("127.0.0.1", 0))?
            .local_addr()?
            .port()
            .to_string();
        let root = env::temp_dir().join(format!("shared rust {} {port}", std::process::id()));
        fs::create_dir(&root)?;
        let mut fixture = Self {
            bin,
            root,
            trees: vec![],
            port,
        };
        // Use Git's own absolute spelling, including macOS /private/tmp.
        git(&fixture.root, &["init", "-q", "base"])?;
        let path = git(
            &fixture.root.join("base"),
            &["rev-parse", "--show-toplevel"],
        )?;
        let base = PathBuf::from(path.lines().next().unwrap_or_default())
            .components()
            .collect::<PathBuf>();
        let parent = base
            .parent()
            .ok_or_else(|| io::Error::other("invalid temporary repository path"))?;
        fixture.trees = std::iter::once(base.clone())
            .chain((0..agents).map(|i| parent.join(format!("agent {i}"))))
            .collect();
        fs::write(base.join("Cargo.toml"),"[package]\nname='example'\nversion='0.1.0'\nedition='2021'\n[workspace]\n[features]\nalt=[]\n[profile.release]\nincremental=true\ncodegen-units=64\n")?;
        fs::create_dir(base.join("src"))?;
        let mut lib = String::from(
            r#"
mod input;
#[test] fn local(){
 let dir=std::env::current_dir().unwrap();
 assert_eq!(std::path::Path::new(env!("CARGO_MANIFEST_DIR")),dir);
 let expected=std::fs::read_to_string(dir.join("expected")).unwrap();
 assert_eq!(input::value(),expected.trim().parse::<u64>().unwrap());
 assert_eq!(cfg!(feature="alt"),std::env::var_os("EXPECT_ALT").is_some());
}
"#,
        );
        for i in 0..modules {
            lib.push_str(&format!("mod m{i};\n"));
            let mut m = String::new();
            for j in 0..32 {
                m.push_str(&format!("#[inline(never)] pub fn f{j}(mut x:u64)->u64{{for _ in 0..{}{{x=x.wrapping_mul({}).rotate_left({})^123;}}x}}\n",j+2,i+13,j+1));
            }
            m.push_str("#[test] fn exercise(){");
            for j in 0..32 {
                m.push_str(&format!("std::hint::black_box(f{j}(123));"));
            }
            m.push('}');
            fs::write(base.join(format!("src/m{i}.rs")), m)?;
        }
        fs::write(base.join("src/lib.rs"), lib)?;
        Self::edit(&base, 0)?;
        git(&base, &["add", "."])?;
        git(
            &base,
            &[
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.org",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-qm",
                "seed",
            ],
        )?;
        Ok(fixture)
    }
    pub fn edit(dir: &Path, n: usize) -> io::Result<()> {
        fs::write(
            dir.join("src/input.rs"),
            format!("pub fn value()->u64{{{n}}}\n"),
        )?;
        fs::write(dir.join("expected"), n.to_string())
    }
    pub fn checkout(&self) -> io::Result<()> {
        for (i, t) in self.trees.iter().enumerate().skip(1) {
            git(
                &self.trees[0],
                &[
                    "worktree",
                    "add",
                    "-q",
                    "--detach",
                    t.to_str()
                        .ok_or_else(|| io::Error::other("non-UTF8 temporary directory"))?,
                ],
            )?;
            Self::edit(t, i)?;
        }
        Ok(())
    }
    pub fn command(&self, i: usize, skyforge: bool) -> io::Result<Command> {
        let mut c = if skyforge {
            let mut c = Command::new(&self.bin);
            c.arg("skyforge");
            c
        } else {
            Command::new(env::var_os("CARGO").unwrap_or_else(|| "cargo".into()))
        };
        for key in [
            "CARGO_TARGET_DIR",
            "CARGO_BUILD_TARGET_DIR",
            "CARGO_BUILD_BUILD_DIR",
            "RUSTC_WRAPPER",
            "RUSTC_WORKSPACE_WRAPPER",
            "SKYFORGE_INNER_WRAPPER",
            "SKYFORGE_IN_COMPILER",
            "SKYFORGE_SHARE",
            "SKYFORGE_COPIES",
            "SKYFORGE_TRACE_TAG",
            "SKYFORGE_INTERNAL_STORE",
            "SKYFORGE_INTERNAL_ROOTS",
            "SKYFORGE_INTERNAL_SOURCE",
            "SKYFORGE_BORROW_METADATA",
            "SKYFORGE_DIRECT_SEED",
            "SKYFORGE_INTERNAL_MAP_DEPS",
            "EXPECT_ALT",
            "GIT_DIR",
            "GIT_COMMON_DIR",
            "GIT_WORK_TREE",
        ] {
            c.env_remove(key);
        }
        c.current_dir(&self.trees[i])
            .env("SKYFORGE_PORT", &self.port)
            .env("SKYFORGE_JOBS", "8")
            .env("SKYFORGE_LINK_JOBS", "8")
            .env("SKYFORGE_TRACE", "1")
            .env(
                "SKYFORGE_WORKTREES",
                env::join_paths(&self.trees).map_err(io::Error::other)?,
            );
        Ok(c)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.root);
    }
}
