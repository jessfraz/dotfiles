"""Exercise cleanup against disposable repositories and real open files."""

import os
import py_compile
import runpy
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "cleanup-build-caches"
sys.path.insert(0, str(SCRIPT.parent))
TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"


@unittest.skipUnless(shutil.which("lsof"), "lsof is required to inspect active caches")
class CleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name).resolve()
        self.env = dict(
            os.environ,
            HOME=str(self.home),
            GIT_CONFIG_GLOBAL="/dev/null",
            DOCKER_CONTEXT="",
            DOCKER_HOST="tcp://127.0.0.1:1",
        )

    def cache(self, relative: str, *, cargo: bool = True) -> Path:
        path = self.home / relative
        path.mkdir(parents=True)
        if cargo:
            (path / "CACHEDIR.TAG").write_text(TAG)
            (path / "debug").mkdir()
        (path / "artifact").write_bytes(b"compiled output" * 1024)
        return path

    def run_cleanup(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            cwd=self.home,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )

    def test_removes_generated_caches_without_sources_logs_or_git_backups(self) -> None:
        task = self.cache(".cache/task-target")
        worktree = self.cache(".codex/worktrees/job/project/target-cache")
        saved = self.cache(
            ".codex/cleanup/job/preserved-build-artifacts/project/target"
        )
        node = self.cache(
            ".codex/cleanup/job/preserved-build-artifacts/project/dashboard/node_modules",
            cargo=False,
        )
        repo = self.home / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "Cargo.toml").write_text("[package]\nname='fixture'\n")
        (repo / ".gitignore").write_text("target/\n")
        local = self.cache("project/target")
        source = repo / "source.rs"
        source.write_text("source")
        log = self.home / ".codex/sessions/log.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text("history")
        backup = self.home / ".codex/cleanup/job/borrowed-submodule-objects/objects"
        backup.mkdir(parents=True)
        (backup / "commit").write_text("unique Git object")
        runtime = self.cache(".cache/codex-runtimes/node_modules", cargo=False)
        result = self.run_cleanup()
        for path in (task, worktree, saved, node, local):
            self.assertFalse(path.exists(), result.stdout)
        self.assertEqual(source.read_text(), "source")
        self.assertEqual(log.read_text(), "history")
        self.assertEqual((backup / "commit").read_text(), "unique Git object")
        self.assertTrue(runtime.exists())
        self.assertIn("Removed 5 build caches", result.stdout)

    def test_excluded_paths_preserve_their_caches_while_idle_caches_are_removed(
        self,
    ) -> None:
        held = self.cache(".cache/held-project/target")
        nested = self.cache(".cache/nested-target")
        linked = self.cache(".cache/linked-target")
        source = self.home / "source.txt"
        source.write_text("source")
        link = linked / "held-link"
        link.symlink_to(source)
        idle = self.cache(".cache/idle-target")
        arguments = (
            "--exclude",
            str(held.parent),
            "--exclude",
            str(nested / "artifact"),
            "--exclude",
            str(link),
        )

        preview = self.run_cleanup("--dry-run", *arguments)
        self.assertTrue(idle.exists(), preview.stdout)
        self.assertIn(f"WOULD REMOVE {idle}", preview.stdout)
        result = self.run_cleanup(*arguments)
        for cache in (held, nested, linked):
            self.assertEqual(
                (cache / "artifact").read_bytes(), b"compiled output" * 1024
            )
            self.assertIn(f"SKIP {cache}", result.stdout)
        self.assertTrue(link.is_file())
        self.assertEqual(source.read_text(), "source")
        self.assertFalse(idle.exists(), result.stdout)

    def test_excluded_cache_still_protects_its_shared_target(self) -> None:
        held = self.cache(".cache/held-target")
        shared = self.cache(".cache/shared-target")
        (held / "shared").symlink_to(shared, target_is_directory=True)
        idle = self.cache(".cache/idle-target")

        result = self.run_cleanup("--exclude", str(held))
        self.assertTrue(held.exists(), result.stdout)
        self.assertTrue(shared.exists(), result.stdout)
        self.assertTrue((held / "shared" / "artifact").is_file())
        self.assertFalse(idle.exists(), result.stdout)

    def test_next_builds_are_previewed_and_removed_without_unignored_or_tracked_files(
        self,
    ) -> None:
        repo = self.home / "zoo/website"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        generated = []
        for relative in ("app", "packages/docs"):
            project = repo / relative
            project.mkdir(parents=True)
            (project / "package.json").write_text('{"name":"fixture"}\n')
            (project / ".gitignore").write_text(".next/\n")
            generated.append(self.cache(f"zoo/website/{relative}/.next", cargo=False))
        unignored = repo / "unignored"
        unignored.mkdir()
        (unignored / "package.json").write_text('{"name":"source"}\n')
        source = self.cache("zoo/website/unignored/.next", cargo=False)
        tracked = repo / "tracked"
        tracked.mkdir()
        (tracked / "package.json").write_text('{"name":"source"}\n')
        (tracked / ".gitignore").write_text(".next/\n")
        tracked_cache = self.cache("zoo/website/tracked/.next", cargo=False)
        subprocess.run(
            ["git", "-C", str(repo), "add", "-f", "tracked/.next/artifact"], check=True
        )
        orphan = self.cache("zoo/website/no-project/.next", cargo=False)
        preview = self.run_cleanup("--dry-run")
        for cache in generated:
            self.assertTrue(cache.exists(), preview.stdout)
            self.assertIn(f"WOULD REMOVE {cache}", preview.stdout)
        result = self.run_cleanup()
        for cache in generated:
            self.assertFalse(cache.exists(), result.stdout)
        for cache in (source, tracked_cache, orphan):
            self.assertTrue((cache / "artifact").is_file(), result.stdout)
        self.assertIn("not ignored by its repository", result.stdout)
        self.assertIn("contains tracked source files", result.stdout)

    def test_self_ignored_python_caches_are_previewed_and_removed(self) -> None:
        repo = self.home / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        caches = []
        for relative in (
            ".pytest_cache",
            ".ruff_cache",
            "packages/library/.ruff_cache",
        ):
            cache = self.cache(f"project/{relative}", cargo=False)
            (cache.parent / "pyproject.toml").write_text('[project]\nname="fixture"\n')
            (cache / ".gitignore").write_text("*\n")
            nested = cache / "nested"
            nested.mkdir()
            (nested / "artifact with\na newline").write_text("generated output")
            caches.append(cache)

        preview = self.run_cleanup("--dry-run")
        for cache in caches:
            self.assertTrue(cache.exists(), preview.stdout)
            self.assertIn(f"WOULD REMOVE {cache}", preview.stdout)

        result = self.run_cleanup()
        for cache in caches:
            self.assertFalse(cache.exists(), result.stdout)
            self.assertTrue((cache.parent / "pyproject.toml").is_file())

    def test_self_ignored_caches_preserve_unignored_and_tracked_files(self) -> None:
        repo = self.home / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        caches = []
        for name in ("unignored", "tracked"):
            cache = self.cache(f"project/{name}/.ruff_cache", cargo=False)
            (cache.parent / "pyproject.toml").write_text('[project]\nname="fixture"\n')
            (cache / ".gitignore").write_text("*\n!keep.txt\n")
            (cache / "keep.txt").write_text("preserve this file")
            caches.append(cache)
        subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "add",
                "-f",
                "tracked/.ruff_cache/keep.txt",
            ],
            check=True,
        )

        result = self.run_cleanup()
        for cache in caches:
            self.assertEqual((cache / "keep.txt").read_text(), "preserve this file")
            self.assertTrue((cache / "artifact").is_file(), result.stdout)
        self.assertIn("not ignored by its repository", result.stdout)
        self.assertIn("contains tracked source files", result.stdout)

    def test_nested_python_bytecode_is_previewed_and_removed_without_a_manifest(
        self,
    ) -> None:
        repo = self.home / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".gitignore").write_text("__pycache__/\n")
        sources = []
        caches = []
        for relative in ("module.py", "src/package/module.py"):
            source = repo / relative
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("value = 42\n")
            bytecode = Path(py_compile.compile(str(source), doraise=True))
            self.assertTrue(bytecode.is_file())
            sources.append(source)
            caches.append(bytecode.parent)

        preview = self.run_cleanup("--dry-run")
        for cache in caches:
            self.assertTrue(cache.exists(), preview.stdout)
            self.assertIn(f"WOULD REMOVE {cache}", preview.stdout)

        result = self.run_cleanup()
        for cache in caches:
            self.assertFalse(cache.exists(), result.stdout)
        for source in sources:
            self.assertEqual(source.read_text(), "value = 42\n")

    def test_python_bytecode_caches_preserve_unignored_tracked_and_linked_files(
        self,
    ) -> None:
        repo = self.home / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".gitignore").write_text("tracked/__pycache__/\nshared/__pycache__/\n")
        bytecodes = {}
        for name in ("unignored", "tracked", "shared"):
            source = repo / name / "module.py"
            source.parent.mkdir()
            source.write_text("value = 42\n")
            bytecodes[name] = Path(py_compile.compile(str(source), doraise=True))
        subprocess.run(
            ["git", "-C", str(repo), "add", "-f", str(bytecodes["tracked"])],
            check=True,
        )
        link = repo / "shared-bytecode"
        link.symlink_to(bytecodes["shared"].parent, target_is_directory=True)
        root_link = repo / "__pycache__"
        root_link.symlink_to(bytecodes["shared"].parent, target_is_directory=True)

        result = self.run_cleanup()
        for bytecode in bytecodes.values():
            self.assertTrue(bytecode.is_file(), result.stdout)
        self.assertTrue(link.is_dir())
        self.assertTrue(root_link.is_symlink())
        self.assertIn("not ignored by its repository", result.stdout)
        self.assertIn("contains tracked source files", result.stdout)
        self.assertIn("referenced by symlink", result.stdout)
        self.assertIn("symlink root", result.stdout)

    def test_open_file_skips_busy_cache_and_continues_with_idle_cache(self) -> None:
        busy = self.cache(".cache/busy-target")
        idle = self.cache(".cache/idle-target")
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; f=open(sys.argv[1]); print('ready', flush=True); sys.stdin.read()",
                str(busy / "artifact"),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            result = self.run_cleanup()
            self.assertTrue(busy.exists(), result.stdout)
            self.assertFalse(idle.exists(), result.stdout)
            self.assertIn("in use by", result.stdout)
            self.assertIn("skipped 1", result.stdout)
        finally:
            process.communicate(timeout=10)

    @unittest.skipUnless(
        sys.platform == "darwin" and os.environ.get("CLEANUP_TEST_LIVE_SCANNER") == "1",
        "opt-in live macOS storage scanner check",
    )
    def test_storage_management_scanner_traversal_does_not_block_cleanup(self) -> None:
        module = runpy.run_path(str(SCRIPT))
        opened = module["OpenFiles"]()
        opened.refresh()
        # Use one captured real process snapshot so a moving scanner does not
        # turn this into a timing test. CI without this service uses the native
        # transcript regression instead.
        for pid, command, descriptor, path in opened.files:
            if command != "StorageManagementService" or descriptor != "cwd":
                continue
            if any(
                owner != pid and (other == path or path in other.parents)
                for owner, _, _, other in opened.files
            ):
                continue
            self.assertIsNone(opened.busy(module["Cache"](path)))
            return
        self.skipTest("no isolated StorageManagementService traversal is active")

    def test_native_scanner_records_preserve_real_read_write_and_execution_use(
        self,
    ) -> None:
        module = runpy.run_path(str(SCRIPT))
        # Captured macOS lsof fields, with PID and scanned paths anonymized.
        # Both a cwd and read-only directory descriptors occur during traversal.
        transcript = (
            b"p22828\0cStorageManagementService\0\n"
            b"fcwd\0a \0tDIR\0n/fixture-cache/debug\0\n"
            b"ftxt\0a \0tREG\0n/System/Library/PrivateFrameworks/StorageManagement.framework/PlugIns/StorageManagementService\0\n"
            b"f3\0ar\0tDIR\0n/fixture-cache/debug\0\n"
        )
        cache = module["Cache"](Path("/fixture-cache"))
        for extra, blocked in [
            (b"", False),
            (b"f4\0ar\0tREG\0n/fixture-cache/input\0\n", True),
            (b"f4\0aw\0tDIR\0n/fixture-cache/debug\0\n", True),
            (b"f4\0au\0tREG\0n/fixture-cache/output\0\n", True),
            (b"ftxt\0a \0tREG\0n/fixture-cache/runtime\0\n", True),
            (b"p12345\0cworker\0fcwd\0a \0tDIR\0n/fixture-cache/debug\0\n", True),
        ]:
            with self.subTest(extra=extra):
                opened = module["OpenFiles"]()
                opened.files, opened.scanner_traversals = module["parse_open_files"](
                    transcript + extra
                )
                opened.checked = time.monotonic()
                self.assertEqual(opened.busy(cache) is not None, blocked)
        impostor = transcript.replace(
            b"/System/Library/PrivateFrameworks/StorageManagement.framework/PlugIns/StorageManagementService",
            b"/usr/local/bin/StorageManagementService",
        )
        opened = module["OpenFiles"]()
        opened.files, opened.scanner_traversals = module["parse_open_files"](impostor)
        opened.checked = time.monotonic()
        self.assertIsNotNone(opened.busy(cache))

    def test_tracked_source_and_symlink_are_skipped_while_idle_cache_is_removed(
        self,
    ) -> None:
        repo = self.home / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "Cargo.toml").write_text("[package]\nname='fixture'\n")
        (repo / ".gitignore").write_text("target/\n")
        tracked = self.cache("project/target")
        subprocess.run(
            ["git", "-C", str(repo), "add", "-f", "target/artifact"], check=True
        )
        destination = self.cache("elsewhere/target")
        link = self.home / ".codex/worktrees/job/target"
        link.parent.mkdir(parents=True)
        link.symlink_to(destination, target_is_directory=True)
        idle = self.cache(".cache/idle-target")
        result = self.run_cleanup()
        self.assertTrue((tracked / "artifact").exists(), result.stdout)
        self.assertTrue(destination.exists(), result.stdout)
        self.assertTrue(link.is_symlink(), result.stdout)
        self.assertFalse(idle.exists(), result.stdout)
        self.assertIn("contains tracked source", result.stdout)
        self.assertIn("symlink root", result.stdout)

    def test_builder_in_repository_preserves_cache_before_opening_output(self) -> None:
        repo = self.home / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "Cargo.toml").write_text("[package]\nname='fixture'\n")
        (repo / ".gitignore").write_text("target/\n")
        cache = self.cache("project/target")
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; print('ready', flush=True); sys.stdin.read()",
            ],
            cwd=repo,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(process.stdout.readline().strip(), "ready")
            result = self.run_cleanup()
            self.assertTrue(cache.exists(), result.stdout)
            self.assertIn("builder", result.stdout)
        finally:
            process.communicate(timeout=10)

    def test_shared_environments_survive_external_links_and_idle_cleanup(self) -> None:
        provider = self.home / "provider"
        consumer = self.home / "zoo/consumer"
        for repo in (provider, consumer):
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (provider / ".gitignore").write_text(".venv/\n")
        (consumer / "package.json").write_text('{"name":"consumer"}\n')
        environments = {}
        for name in ("absolute", "relative", "chained", "generated", "parent"):
            cache = self.cache(f"provider/{name}/.venv", cargo=False)
            (cache / "pyvenv.cfg").write_text("home = /fixture/python\n")
            environments[name] = cache

        links = {
            "snapshot/.venv": environments["absolute"],
            ".tools/python": environments["relative"] / "artifact",
            "links/environment": environments["chained"],
            "node_modules/runtime": environments["generated"] / "artifact",
            "parent-project": environments["parent"].parent,
        }
        for relative, target in links.items():
            link = consumer / relative
            link.parent.mkdir(parents=True, exist_ok=True)
            destination = (
                os.path.relpath(target, link.parent)
                if relative == ".tools/python"
                else target
            )
            link.symlink_to(destination, target_is_directory=target.is_dir())
        chained = consumer / "chained-python"
        chained.symlink_to("links/environment/artifact")
        idle = self.cache(".cache/idle-target")
        (idle / "current").symlink_to("debug", target_is_directory=True)

        preview = self.run_cleanup("--dry-run")
        self.assertTrue(idle.exists(), preview.stdout)
        self.assertIn(f"WOULD REMOVE {idle}", preview.stdout)
        result = self.run_cleanup()
        for cache in environments.values():
            self.assertTrue((cache / "artifact").is_file(), result.stdout)
            self.assertIn(f"SKIP {cache}: referenced by symlink", result.stdout)
        for relative in links:
            self.assertTrue((consumer / relative).exists(), result.stdout)
        self.assertTrue(chained.is_file(), result.stdout)
        self.assertFalse(idle.exists(), result.stdout)

    def test_external_links_through_cache_symlinks_preserve_environments(self) -> None:
        provider = self.home / "provider"
        subprocess.run(["git", "init", "-q", str(provider)], check=True)
        (provider / ".gitignore").write_text(".venv/\n")
        consumer = self.home / "zoo/consumer"
        consumer.mkdir(parents=True)
        interpreter = Path(sys.executable).resolve()
        environments = []
        links = []
        for name in ("file", "directory"):
            cache = self.cache(f"provider/{name}/.venv", cargo=False)
            (cache / "pyvenv.cfg").write_text("home = /fixture/python\n")
            if name == "file":
                (cache / "bin").mkdir()
                (cache / "bin/python").symlink_to(interpreter)
                target = cache / "bin/python"
            else:
                (cache / "bin").symlink_to(interpreter.parent, target_is_directory=True)
                target = cache / "bin" / interpreter.name
            link = consumer / name
            link.symlink_to(target)
            environments.append(cache)
            links.append(link)
        idle = self.cache(".cache/idle-target")

        result = self.run_cleanup()
        for cache in environments:
            self.assertTrue((cache / "artifact").is_file(), result.stdout)
            self.assertIn(f"SKIP {cache}: referenced by symlink", result.stdout)
        for link in links:
            self.assertTrue(link.is_file(), result.stdout)
            self.assertEqual(link.resolve(), interpreter)
        self.assertFalse(idle.exists(), result.stdout)

    @unittest.skipIf(os.geteuid() == 0, "root bypasses fixture permissions")
    def test_unreadable_reference_directory_preserves_cache(self) -> None:
        repo = self.home / "project"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        private = repo / ".private"
        private.mkdir()
        cache = self.cache(".cache/shared-target")
        (private / "shared").symlink_to(cache, target_is_directory=True)
        private.chmod(0)
        self.addCleanup(private.chmod, 0o700)

        result = self.run_cleanup()
        self.assertTrue((cache / "artifact").is_file(), result.stdout)
        self.assertIn("could not inspect shared cache references", result.stdout)

    def test_bare_git_repository_inside_cache_retains_unique_objects(self) -> None:
        cache = self.cache(".cache/task-target")
        bare = cache / "local-history.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        stored = subprocess.run(
            ["git", "--git-dir", str(bare), "hash-object", "-w", "--stdin"],
            input="irreplaceable local history",
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "--git-dir", str(bare), "update-ref", "refs/tags/keep", stored],
            check=True,
        )
        idle = self.cache(".cache/idle-target")
        result = self.run_cleanup()
        self.assertTrue(cache.exists(), result.stdout)
        self.assertFalse(idle.exists(), result.stdout)
        recovered = subprocess.run(
            ["git", "--git-dir", str(bare), "cat-file", "blob", "refs/tags/keep"],
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        self.assertEqual(recovered, "irreplaceable local history")
        self.assertIn("bare Git repository", result.stdout)

    def test_dry_run_preserves_caches_and_skips_following_package_cleanup(self) -> None:
        cache = self.cache(".cache/task-target")
        commands = self.home / "commands"
        commands.mkdir()
        (commands / "cleanup-build-caches").symlink_to(SCRIPT)
        # If the shell function falls through, a real executable records it.
        for name in ("uv", "npm", "yarn", "go", "sudo"):
            command = commands / name
            command.write_text(
                '#!/bin/sh\nprintf called >> "$HOME/package-cleanup-called"\n'
            )
            command.chmod(0o755)
        result = subprocess.run(
            [
                "bash",
                "--noprofile",
                "--norc",
                "-c",
                'source "$1"; cleanup --dry-run',
                "bash",
                str(ROOT / ".functions"),
            ],
            env=dict(self.env, PATH=f"{commands}:{os.environ['PATH']}"),
            cwd=self.home,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        self.assertTrue(cache.exists(), result.stdout)
        self.assertFalse((self.home / "package-cleanup-called").exists())
        self.assertIn("WOULD REMOVE", result.stdout)

    def test_cleanup_previews_and_prunes_only_local_docker_cache(self) -> None:
        commands = self.home / "commands"
        commands.mkdir()
        for name in (
            "cleanup-build-caches", "cleanup-worktrees", "uv", "npm", "yarn", "go", "sudo"
        ):
            command = commands / name
            command.write_text("#!/bin/sh\nexit 0\n")
            command.chmod(0o755)
        docker = commands / "docker"
        docker.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/docker-calls"\n'
            'case "$*" in\n'
            '  "context show") echo fixture ;;\n'
            '  "context inspect fixture --format "*) printf "%s\\n" "$TEST_DOCKER_ENDPOINT" ;;\n'
            '  "--context fixture system df "*) printf "Images 12GB\\nBuild Cache 3GB\\nLocal Volumes 8GB\\n" ;;\n'
            '  "--context fixture buildx inspect fixture") '
            'printf "Driver: docker\\nEndpoint: %s\\n" "$TEST_BUILDER_ENDPOINT" ;;\n'
            'esac\n'
        )
        docker.chmod(0o755)
        calls = self.home / "docker-calls"
        socket_path = self.home / "docker.sock"

        def run(endpoint: str, builder: str, *args: str) -> str:
            calls.write_text("")
            result = subprocess.run(
                [
                    "bash", "--noprofile", "--norc", "-ec",
                    'source "$1"; shift; cleanup "$@"',
                    "bash", str(ROOT / ".functions"), *args,
                ],
                cwd=self.home,
                env=dict(
                    self.env,
                    PATH=f"{commands}:{os.environ['PATH']}",
                    TEST_DOCKER_ENDPOINT=endpoint,
                    TEST_BUILDER_ENDPOINT=builder,
                ),
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            return result.stdout

        with socket.socket(socket.AF_UNIX) as local_socket:
            local_socket.bind(str(socket_path))
            endpoint = f"unix://{socket_path}"
            preview = run(endpoint, "fixture", "--dry-run")
            self.assertIn("Images 12GB", preview)
            self.assertIn("Build Cache 3GB", preview)
            self.assertNotIn("Local Volumes", preview)
            self.assertNotIn("prune", calls.read_text())

            run("ssh://remote", "fixture")
            self.assertEqual(len(calls.read_text().splitlines()), 2)

            run(endpoint, "ssh://remote")
            self.assertIn("image prune", calls.read_text())
            self.assertNotIn("buildx prune", calls.read_text())

            run(endpoint, "fixture")
            self.assertEqual(
                calls.read_text().splitlines()[2:],
                [
                    "--context fixture image prune --all --force",
                    "--context fixture buildx inspect fixture",
                    "--context fixture buildx prune --builder fixture --all --force",
                ],
            )

    @unittest.skipUnless(
        shutil.which("uv"), "uv is required to exercise its cache lock"
    )
    def test_package_cleanup_skips_busy_uv_cache_and_continues(self) -> None:
        commands = self.home / "commands"
        commands.mkdir()
        for name in (
            "cleanup-build-caches",
            "cleanup-worktrees",
            "npm",
            "yarn",
            "go",
            "sudo",
        ):
            command = commands / name
            command.write_text(
                '#!/bin/sh\nprintf "%s\\n" "${0##*/}" >> "$HOME/cleanup-steps"\n'
            )
            command.chmod(0o755)
        cache = self.home / "uv-cache"
        env = dict(
            self.env,
            PATH=f"{commands}:{os.environ['PATH']}",
            UV_CACHE_DIR=str(cache),
            UV_LOCK_TIMEOUT="300",
        )
        cleanup = [
            "bash",
            "--noprofile",
            "--norc",
            "-ec",
            'source "$1"; cleanup',
            "bash",
            str(ROOT / ".functions"),
        ]
        with subprocess.Popen(
            [
                "uv",
                "run",
                "--offline",
                "--no-project",
                "--no-sync",
                "--no-python-downloads",
                "--python",
                sys.executable,
                "python",
                "-c",
                "import sys; print('ready', flush=True); sys.stdin.read()",
            ],
            env=env,
            cwd=self.home,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as holder:
            self.assertIsNotNone(holder.stdout)
            readable, _, _ = select.select([holder.stdout], [], [], 10)
            self.assertTrue(readable, "uv run did not start its child")
            self.assertEqual(holder.stdout.readline().strip(), "ready")
            artifact = cache / "artifact"
            artifact.write_text("keep while uv is running")
            with subprocess.Popen(
                cleanup,
                env=env,
                cwd=self.home,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            ) as cleaner:
                try:
                    stdout, stderr = cleaner.communicate(timeout=5)
                finally:
                    if cleaner.poll() is None:
                        os.killpg(cleaner.pid, signal.SIGKILL)
                        cleaner.communicate()
                self.assertEqual(cleaner.returncode, 0, stdout + stderr)
            self.assertIn("Skipping uv cache cleanup", stdout)
            self.assertTrue(artifact.is_file())
            expected = [
                "cleanup-build-caches",
                "cleanup-worktrees",
                "npm",
                "yarn",
                "yarn",
                "go",
                "sudo",
            ]
            self.assertEqual(
                (self.home / "cleanup-steps").read_text().splitlines(), expected
            )

        result = subprocess.run(
            cleanup,
            env=env,
            cwd=self.home,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertNotIn("Skipping uv cache cleanup", result.stdout)
        self.assertFalse(artifact.exists())
        self.assertEqual(
            (self.home / "cleanup-steps").read_text().splitlines(), expected * 2
        )


if __name__ == "__main__":
    unittest.main()
