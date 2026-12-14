# Emborg Settings

# License {{{1
# Copyright (C) 2018-2024 Kenneth S. Kundert
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see http://www.gnu.org/licenses.

# Imports {{{1
import errno
import os
import re
import arrow
from inform import (
    Color,
    Error,
    LoggingCache,
    codicil,
    comment,
    conjoin,
    cull,
    dedent,
    display,
    done,
    error,
    errors_accrued,
    full_stop,
    get_informer,
    indent,
    is_str,
    is_collection,
    join,
    log,
    narrate,
    output,
    plural,
    render,
    warn,
)
from .shlib import (
    Run, cd, cwd, getmod, mv, render_command, rm, to_path,
    set_prefs as set_shlib_prefs
)
from .collection import Collection, split_lines
from .hooks import Hooks
from .patterns import (
    check_excludes,
    check_excludes_files,
    check_patterns,
    check_patterns_files,
    check_roots,
)
from .preferences import (
    BORG,
    BORG_SETTINGS,
    CONFIG_DIR,
    CONFIGS_SETTING,
    DATA_DIR,
    DATE_FILE,
    DEFAULT_CONFIG_SETTING,
    DEFAULT_ENCODING,
    INCLUDE_SETTING,
    INITIAL_HOME_CONFIG_FILE_CONTENTS,
    INITIAL_ROOT_CONFIG_FILE_CONTENTS,
    INITIAL_SETTINGS_FILE_CONTENTS,
    LOCK_FILE,
    LOG_FILE,
    PREV_LOG_FILE,
    PROGRAM_NAME,
    SETTINGS_FILE,
    convert_name_to_option,
)
from .python import PythonFile
from .utilities import getfullhostname, gethostname, getusername

# Globals {{{1
borg_commands_with_dryrun = "create delete extract prune upgrade recreate".split()
set_shlib_prefs(use_inform=True, log_cmd=True, encoding=DEFAULT_ENCODING)

# Utilities {{{1
hostname = gethostname()
fullhostname = getfullhostname()
username = getusername()

# borg_options_arg_count {{{2
borg_options_arg_count = {
    "borg": 1,
    "--exclude": 1,
    "--exclude-from": 1,
    "--first": 1,
    "--format": 1,
    "--last": 1,
    "--pattern": 1,
    "--patterns-from": 1,
    "--encryption": 1,
}
for name, attrs in BORG_SETTINGS.items():
    if "arg" in attrs and attrs["arg"]:
        borg_options_arg_count[convert_name_to_option(name)] = 1

# ConfigQueue {{{1
class ConfigQueue:
    def __init__(self, command=None):
        self.uninitialized = True
        if command:
            self.requires_exclusivity = command.REQUIRES_EXCLUSIVITY
            self.composite_config_response = command.COMPOSITE_CONFIGS
            self.show_config_name = command.SHOW_CONFIG_NAME
            self.log_command = command.LOG_COMMAND
        else:
            # This is a result of an API call.
            # This will largely constrain use to scalar configs, if a composite
            # config is given, the only thing the user will be able to do is to
            # ask for the child configs.
            self.requires_exclusivity = True
            self.composite_config_response = 'restricted'
            self.show_config_name = False
            self.log_command = True

    def initialize(self, name, settings):
        self.uninitialized = False
        all_configs = Collection(settings.get(CONFIGS_SETTING, ""))
        default = settings.get(DEFAULT_CONFIG_SETTING)

        # identify the available configurations and config groups
        config_groups = {}
        for config in all_configs:
            if "=" in config:
                group, _, sub_configs = config.partition("=")
                sub_configs = sub_configs.split(",")
            else:
                group = config
                sub_configs = [config]
            config_groups[group] = sub_configs

        # get the name of the desired configuration and assure it exists
        if not name:
            name = default
        if name:
            # a comma-separated list of configs may be given, in which case an
            # ad-hoc composite config is formed from the listed configs/groups
            requested = [n.strip() for n in name.split(",") if n.strip()]
            for n in requested:
                if n not in config_groups:
                    raise Error(
                        "unknown configuration.",
                        culprit = n,
                        codicil = (
                            "Perhaps you forgot to add it to the ‘configurations’ setting?.",
                            f"Choose from: {conjoin(all_configs)}.",
                        )
                    )
        else:
            if len(config_groups) > 0:
                requested = [list(config_groups.keys())[0]]
            else:
                raise Error("no known configurations.", culprit=CONFIGS_SETTING)

        # set the config queue
        # expand each requested config/group into its subconfigs, then convert
        # to a list while preserving order and eliminating dupes
        configs = []
        for n in requested:
            configs.extend(config_groups[n])
        configs = list(dict.fromkeys(configs))
        self.configs = configs[:]
        num_configs = len(configs)
        if num_configs > 1:
            if self.composite_config_response == "error":
                raise Error("command does not support composite configs.", culprit=name)
        elif num_configs < 1:
            raise Error("empty composite config.", culprit=name)

        if self.composite_config_response == "first":
            self.remaining_configs = configs[0:1]
        elif self.composite_config_response == "none":
            self.remaining_configs = [None]
        else:
            self.remaining_configs = list(reversed(configs))

        # determine whether to display sub-config name
        if self.show_config_name:
            self.show_config_name = 'first'
            if len(self.remaining_configs) <= 1:
                self.show_config_name = False


    def get_active_config(self):
        active_config = self.remaining_configs.pop()
        if self.show_config_name:
            if self.show_config_name != 'first':
                display()
            display("===", active_config, "===")
            self.show_config_name = True
        return active_config

    def __bool__(self):
        return bool(self.uninitialized or self.remaining_configs)


# Emborg class {{{1
class Emborg:
    """Emborg Settings

    config (str):
        Name of desired configuration. Passed only when reading the top level
        settings file. Default is the default configuration as specified in the
        settings file, or if that is not specified then the first configuration
        given is used.
    emborg_opts ([str])
        A list of Emborg options chosen from “verbose”, “narrate”, “dry-run”,
        and “no-log”.
    config_dir (str, Path)
        Path to configurations directory.  Normally this is not specified.
        Give it only when overriding the default configurations directory.
    """
    # Constructor {{{2
    def __init__(self, config=None, emborg_opts=(), config_dir=None, **kwargs):
        self.settings = dict()
        self.do_not_expand = ()
        self.emborg_opts = emborg_opts

        # reset the logfile so anything logged after this is placed in the
        # logfile for this config
        get_informer().set_logfile(LoggingCache())
        self.config_dir = to_path(config_dir if config_dir else CONFIG_DIR)
        self.read_config(name=config, **kwargs)
        self.check()
        set_shlib_prefs(encoding=self.encoding if self.encoding else DEFAULT_ENCODING)
        self.hooks = Hooks(self)
        self.borg_ran = False

        # set colorscheme
        if self.colorscheme:
            colorscheme = self.colorscheme.lower()
            if colorscheme == 'none':
                get_informer().colorscheme = None
            elif colorscheme in ('light', 'dark'):
                get_informer().colorscheme = colorscheme
            else:
                warn(f'unknown colorscheme: {self.colorscheme}.')

    # read_config() {{{2
    def read_config(self, name=None, **kwargs):
        if '_include_path' in kwargs:
            # we are reading an include file
            path = kwargs['_include_path']
            parent = path.parent
            settings = PythonFile(path).run()
            includes = Collection(
                settings.get(INCLUDE_SETTING),
                split_lines,
                comment="#",
                strip=True,
                cull=True,
            )
        else:
            # this is the base-level settings file
            parent = self.config_dir
            if not parent.exists():
                # config dir does not exist, create and populate it
                narrate("creating config directory:", str(parent))
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                for fname, contents in [
                    (SETTINGS_FILE, INITIAL_SETTINGS_FILE_CONTENTS),
                    ("root", INITIAL_ROOT_CONFIG_FILE_CONTENTS),
                    ("home", INITIAL_HOME_CONFIG_FILE_CONTENTS),
                ]:
                    path = parent / fname
                    path.write_text(contents)
                    path.chmod(0o600)
                output(
                    f"Configuration directory created: {parent!s}.",
                    "Includes example settings files. Edit them to suit your needs.",
                    "Search for and replace any fields delimited with ⟪ and ⟫.",
                    "Delete any configurations you do not need.",
                    "Generally you will use either home or root, but not both.",
                    sep="\n",
                )
                done()

            # read the shared settings file
            path = PythonFile(parent, SETTINGS_FILE)
            self.settings_filename = path.path
            settings = path.run()

            # initialize the config queue
            queue = kwargs.get('queue')
            if not queue:
                # this is a request through the API
                queue = ConfigQueue()
            if queue.uninitialized:
                queue.initialize(name, settings)
            config = queue.get_active_config()
            self.configs = queue.configs
            self.log_command = queue.log_command
            self.requires_exclusivity = queue.requires_exclusivity
            if 'exclusive' in kwargs:
                self.requires_exclusivity = kwargs['exclusive']

            # save config name
            settings["config_name"] = config
            self.config_name = config
            if not config:
                # this happens on composite configs for commands that do not
                # need access to a specific config, such as help and configs
                self.settings.update(settings)
                return

            # get includes
            includes = Collection(settings.get(INCLUDE_SETTING))
            includes = [config] + list(includes.values())

        # check file permissions
        if settings.get("passphrase"):
            if getmod(path) & 0o077:
                warn("file permissions are too loose.", culprit=path)
                codicil(f"Recommend running: chmod 600 {path!s}")

        # add command name to settings so it can be used in expansions
        settings['cmd_name'] = kwargs.get('cmd_name', '')

        self.settings.update(settings)

        # read include files, if any are specified
        for include in includes:
            self.read_config(_include_path=to_path(parent, include))

    # check() {{{2
    def check(self):
        # add some possibly useful placeholders into settings
        home_dir = os.environ.get("HOME")
        if home_dir and "home_dir" not in self.settings:
            self.settings["home_dir"] = home_dir
        self.settings["config_dir"] = CONFIG_DIR
        self.settings["log_dir"] = DATA_DIR
        self.do_not_expand = Collection(self.settings.get("do_not_expand", ""))

        # gather the string valued settings together (can be used by resolve)
        self.str_settings = {k: v for k, v in self.settings.items() if is_str(v)}

        if not self.config_name:
            # running a command that does not need settings, such as configs
            return

        # complain about required settings that are missing
        missing = []
        required_settings = "repository".split()
        for each in required_settings:
            if not self.settings.get(each):
                missing.append(each)
        if missing:
            m = conjoin(missing)
            raise Error(f"{m}: no value given for {plural(missing):setting}.")

        self.working_dir = to_path(self.settings.get("working_dir", "/"))
        if not self.working_dir.exists():
            raise Error(f"{self.working_dir!s} not found.", culprit="working_dir")
        if not self.working_dir.is_absolute():
            raise Error("must be an absolute path.", culprit="working_dir")

    # handle errors {{{2
    def fail(self, *msg, cmd='<unknown>'):
        msg = join(*msg)
        try:
            msg = msg.decode('ascii', errors='replace')
        except AttributeError:
            pass
        try:
            if self.notify and not Color.isTTY():
                Run(
                    ["mail", "-s", f"{PROGRAM_NAME} failed on {username}@{hostname}"]
                    + self.notify.split(),
                    stdin=dedent(f"""\
                        {PROGRAM_NAME} fails.

                        command: {cmd}
                        config: {self.config_name}
                        source: {username}@{fullhostname}:{', '.join(str(d) for d in self.src_dirs)}
                        destination: {self.repository!s}
                        error message:
                    """) + indent(msg) + "\n",
                    modes="soeW",
                    encoding="ascii",
                )
        except Error:
            pass
        try:
            notifier = self.settings.get("notifier")
            # don't use self.value as we don't want arguments expanded yet
            if notifier and not Color.isTTY():
                Run(
                    self.notifier.format(
                        cmd=cmd,
                        msg=msg,
                        hostname=hostname,
                        user_name=username,
                        prog_name=PROGRAM_NAME,
                    ),
                    modes="SoeW"
                    # need to use the shell as user will generally quote msg
                )
        except Error:
            pass
        except KeyError as e:
            warn("unknown key.", culprit=(self.settings_file, "notifier", e))

    # get value {{{2
    def value(self, name, default=""):
        """Gets value of scalar setting."""
        value = self.settings.get(name, default)
        if not is_str(value) or name in self.do_not_expand:
            return value
        return self.resolve(name, value)

    # get values {{{2
    def values(self, name, default=()):
        """Gets value of list setting."""
        values = Collection(
            self.settings.get(name, default),
            split_lines,
            comment="#",
            strip=True,
            cull=True,
        )
        if name in self.do_not_expand:
            return values
        return [self.resolve(name, v) for v in values]

    # resolve {{{2
    def resolve(self, name, value):
        """Expand any embedded names in value"""

        # escape any double braces
        try:
            value = value.replace("{{", r"\b").replace("}}", r"\e")
        except AttributeError:
            if is_collection(value):
                return [self.resolve(name, v) for v in value]
            if isinstance(value, int) and not isinstance(value, bool):
                return str(value)
            return value

        # expand names contained in braces
        try:
            # build kwargs in a way so that user can override values normally
            # provided by emborg itself in settings file.
            kwargs = dict(
                host_name = hostname,
                user_name = username,
                prog_name = PROGRAM_NAME,
            )
            kwargs.update(self.str_settings)
            resolved = value.format(**kwargs)
        except KeyError as e:
            raise Error("unknown setting.", culprit=e)
        except ValueError as e:
            raise Error(full_stop(e), codicil=name)
        if resolved != value:
            resolved = self.resolve(name, resolved)

        # restore escaped double braces with single braces
        return resolved.replace(r"\b", "{").replace(r"\e", "}")

    # to_path() {{{2
    def to_path(self, s, resolve=True, culprit=None):
        """Converts a string to a path."""
        p = to_path(s)
        if resolve:
            p = to_path(self.working_dir, p)
        if culprit:
            if not p.exists():
                raise Error(f"{p!s} not found.", culprit=culprit)
        return p

    # as_path() {{{2
    def as_path(self, name, resolve=True, must_exist=False, default=None):
        """Converts a setting to a path, without resolution."""
        s = self.value(name, default)
        if s:
            return self.to_path(s, resolve, name if must_exist else None)

    # resolve_patterns() {{{2
    def resolve_patterns(self, borg_opts, skip_checks=False):
        roots = self.src_dirs[:]

        patterns = self.values("patterns")
        if patterns:
            for pattern in check_patterns(
                patterns, roots, self.working_dir, "patterns",
                skip_checks=skip_checks
            ):
                borg_opts.extend(["--pattern", pattern])

        excludes = self.values("excludes")
        if excludes:
            for exclude in check_excludes(excludes, roots, "excludes"):
                borg_opts.extend(["--exclude", exclude])

        patterns_froms = self.as_paths("patterns_from", must_exist=True)
        if patterns_froms:
            check_patterns_files(
                patterns_froms, roots, self.working_dir, skip_checks=skip_checks
            )
            for patterns_from in patterns_froms:
                borg_opts.extend(["--patterns-from", patterns_from])

        exclude_froms = self.as_paths("exclude_from", must_exist=True)
        if exclude_froms:
            check_excludes_files(exclude_froms, roots)
            for exclude_from in exclude_froms:
                borg_opts.extend(["--exclude-from", exclude_from])

        if not skip_checks:
            check_roots(roots, self.working_dir)

        # borg no-longer supports symbolic links as roots
        for root in roots:
            if root.is_symlink():
                error("a root directory must not be a symbolic link.", culprit=root)
            elif root.parent.is_symlink():
                error(
                    "the parent of a root directory must not be a symbolic link.",
                    culprit = root.parent
                )

        if errors_accrued():
            raise Error("stopping due to previously reported errors.")
        self.roots = roots

    # as_paths() {{{2
    def as_paths(self, name, resolve=True, must_exist=False):
        """Convert setting to paths, without resolution."""
        return [
            self.to_path(s, resolve, name if must_exist else None)
            for s in self.values(name)
        ]

    # borg_options() {{{2
    def borg_options(self, cmd, borg_opts, emborg_opts, strip_prefix):
        if not borg_opts:
            borg_opts = []

        # handle special cases first {{{3
        if self.value("verbose"):
            emborg_opts = list(emborg_opts)
            emborg_opts.append("verbose")
        if "verbose" in emborg_opts:
            borg_opts.append("--verbose")
        if "dry-run" in emborg_opts and cmd in borg_commands_with_dryrun:
            borg_opts.append("--dry-run")

        if cmd == "create":
            if "verbose" in emborg_opts and "--list" not in borg_opts:
                borg_opts.append("--list")
            self.resolve_patterns(borg_opts)

        elif cmd == "extract":
            if "verbose" in emborg_opts:
                borg_opts.append("--list")

        elif cmd == "init":
            if self.passphrase or self.passcommand or self.avendesora_account:
                encryption = self.encryption if self.encryption else "repokey"
                borg_opts.append(f"--encryption={encryption}")
                if encryption == "none":
                    warn("passphrase given but not needed as encryption set to none.")
                if encryption.startswith("keyfile"):
                    warn(
                        dedent(f"""
                            you should use “borg key export” to export the
                            encryption key, and then keep that key in a safe
                            place.  You can do this with emborg using “emborg
                            --config {self.config_name} borg key export @repo
                            ❬/.../out-file❭”.  If you lose this key you lose
                            access to your backups.
                        """).strip(),
                        wrap=True,
                    )
            else:
                encryption = self.encryption if self.encryption else "none"
                if encryption != "none":
                    raise Error("passphrase not specified.")
                borg_opts.append(f"--encryption={encryption}")

        if (
            cmd in ["create", "delete", "prune"]
            and "dry-run" not in emborg_opts
            and not ("--list" in borg_opts or "--progress" in borg_opts)
        ):
            # By default we ask for stats to go in the log file.  However if
            # opts contains --list, then the stats will be displayed to user
            # rather than going to logfile, in this case, do not request stats
            # automatically, require user to do it manually.
            if '--stats' not in borg_opts:
                borg_opts.append("--stats")

        # add the borg command line options appropriate to this command {{{3
        for name, attrs in BORG_SETTINGS.items():
            if strip_prefix and name in ["prefix", "glob_archives"]:
                continue
            if cmd in attrs["cmds"] or "all" in attrs["cmds"]:
                opt = convert_name_to_option(name)
                val = self.value(name)
                if val:
                    if "arg" in attrs and attrs["arg"]:
                        borg_opts.extend([opt, str(val)])
                    else:
                        borg_opts.extend([opt])
        return borg_opts

    # publish_passcode() {{{2
    def publish_passcode(self):
        for v in ['BORG_PASSPHRASE', 'BORG_PASSCOMMAND', 'BORG_PASSPHRASE_FD']:
            if v in os.environ:
                narrate(f"Using existing {v}.")
                return

        passcommand = self.value('passcommand')
        passcode = self.passphrase

        # process passcomand
        if passcommand:
            if passcode:
                warn("passphrase unneeded.", culprit="passcommand")
            narrate("Setting BORG_PASSCOMMAND.")
            os.environ['BORG_PASSCOMMAND'] = passcommand
            self.borg_passcode_env_var_set_by_emborg = 'BORG_PASSCOMMAND'
            return

        # get passphrase from avendesora
        if not passcode and self.avendesora_account:
            narrate("running avendesora to access passphrase.")
            try:
                from avendesora import PasswordGenerator

                pw = PasswordGenerator()
                account_spec = self.value("avendesora_account")
                if ':' in account_spec:
                    passcode = str(pw.get_value(account_spec))
                else:
                    account = pw.get_account(self.value("avendesora_account"))
                    field = self.value("avendesora_field", None)
                    passcode = str(account.get_value(field))
            except ImportError:
                raise Error(
                    "Avendesora is not available",
                    "you must specify passphrase in settings.",
                    sep=", ",
                )

        if passcode:
            os.environ['BORG_PASSPHRASE'] = passcode
            narrate("Setting BORG_PASSPHRASE.")
            self.borg_passcode_env_var_set_by_emborg = 'BORG_PASSPHRASE'
            return

        if self.encryption is None:
            self.encryption = "none"
        if self.encryption == "none" or self.encryption.startswith('authenticated'):
            comment("Encryption is disabled.")
            return
        raise Error("Cannot determine the encryption passphrase.")

    # run_user_commands() {{[2
    def run_user_commands(self, setting):
        for i, cmd in enumerate(self.values(setting)):
            narrate(f"staging {setting}[{i}] command.")
            try:
                Run(cmd, "SoEW" if is_str(cmd) else 'soEW')
            except Error as e:
                if is_str(cmd):
                    cmd = cmd.split()
                if 'before' in setting:
                    e.reraise(culprit=(setting, i, cmd[0]))
                elif 'after' in setting:
                    e.report(culprit=(setting, i, cmd[0]))
                else:
                    raise NotImplementedError

        # the following two statements are only useful from run_before_borg
        self.settings[setting] = []  # erase the setting so it is not run again
        self.borg_ran = True  # indicate that before has run so after should run

    # run_borg() {{{2
    def run_borg(
        self,
        cmd,
        args=(),
        borg_opts=None,
        emborg_opts=(),
        strip_prefix=False,
        show_borg_output=False,
        use_working_dir=False,
    ):

        # run the run_before_borg commands
        self.run_user_commands('run_before_borg')

        # prepare the command
        self.publish_passcode()
        if "BORG_PASSPHRASE" in os.environ:
            os.environ["BORG_DISPLAY_PASSPHRASE"] = "no"
        if self.ssh_command:
            os.environ["BORG_RSH"] = self.ssh_command
        environ = {k: v for k, v in os.environ.items() if k.startswith("BORG_")}
        if "BORG_PASSPHRASE" in environ:
            environ["BORG_PASSPHRASE"] = "<redacted>"
        executable = to_path(self.value("borg_executable", BORG))
        borg_opts = self.borg_options(cmd, borg_opts, emborg_opts, strip_prefix)
        command = [executable] + cmd.split() + borg_opts + args
        narrate("Borg-related environment variables:", render(environ))

        # check if ssh agent is present
        if self.needs_ssh_agent:
            if "SSH_AUTH_SOCK" not in os.environ:
                warn(
                    "SSH_AUTH_SOCK environment variable not found.",
                    "Is ssh-agent running?",
                )

        # run the command
        with cd(self.working_dir if use_working_dir else "."):
            narrate("running in:", cwd())
            if "--json" in command or "--json-lines" in command:
                narrating = False
            else:
                narrating = (
                    show_borg_output
                    or "--verbose" in borg_opts
                    or "--progress" in borg_opts
                    or "--list" in borg_opts
                    or "verbose" in emborg_opts
                    or "narrate" in emborg_opts
                )
            if narrating:
                modes = "soeW1"
                display("\nRunning Borg {} command ...".format(cmd))
            else:
                modes = "sOEW1"
            narrate(
                "running:\n{}".format(
                    indent(render_command(command, borg_options_arg_count))
                )
            )
            starts_at = arrow.now()
            log("starts at: {!s}".format(starts_at))
            try:
                borg = Run(command, modes=modes, stdin="", env=os.environ, log=False)
            except Error as e:
                self.report_borg_error(e, cmd)
            finally:
                # remove passcode env variables created by emborg
                if self.borg_passcode_env_var_set_by_emborg:
                    narrate(f"Unsetting {self.borg_passcode_env_var_set_by_emborg}.")
                    del os.environ[self.borg_passcode_env_var_set_by_emborg]
            ends_at = arrow.now()
            log("ends at: {!s}".format(ends_at))
            log("elapsed: {!s}".format(ends_at - starts_at))
        narrate("Borg exit status:", borg.status)
        if borg.status == 1 and borg.stderr:
            warnings = borg.stderr.partition(72*'-')[0]
            warn('warning emitted by Borg:', codicil=warnings)
        if borg.stdout:
            narrate("Borg stdout:")
            narrate(indent(borg.stdout))
        if borg.stderr:
            narrate("Borg stderr:")
            narrate(indent(borg.stderr))

        return borg

    # run_borg_raw() {{{2
    def run_borg_raw(self, args):

        # run the run_before_borg commands
        self.run_user_commands('run_before_borg')

        # prepare the command
        self.publish_passcode()
        os.environ["BORG_DISPLAY_PASSPHRASE"] = "no"
        executable = self.value("borg_executable", BORG)
        remote_path = self.value("remote_path")
        remote_path = ["--remote-path", remote_path] if remote_path else []
        repository = str(self.repository)
        command = (
            [executable]
            + remote_path
            + [a.replace('@repo', repository) for a in args]
        )

        # run the command
        narrate(
            "running:\n{}".format(
                indent(render_command(command, borg_options_arg_count))
            )
        )
        with cd(self.working_dir):
            narrate("running in:", cwd())
            starts_at = arrow.now()
            log("starts at: {!s}".format(starts_at))
            try:
                borg = Run(command, modes="soeW1", env=os.environ, log=False)
            except Error as e:
                self.report_borg_error(e, executable)
            ends_at = arrow.now()
            log("ends at: {!s}".format(ends_at))
            log("elapsed: {!s}".format(ends_at - starts_at))
        if borg.status == 1:
            warn('warning emitted by Borg, see logfile for details.')
        if borg.stdout:
            narrate("Borg stdout:")
            narrate(indent(borg.stdout))
        if borg.stderr:
            narrate("Borg stderr:")
            narrate(indent(borg.stderr))
        if borg.status:
            narrate("Borg exit status:", borg.status)

        return borg

    # report_borg_error() {{{2
    def report_borg_error(self, e, cmd):
        narrate('Borg terminates with exit status:', e.status)
        if e.stdout:
            log('borg stdout:', indent(e.stdout), sep='\n')
        else:
            log('borg stdout: ❬empty❭')
        if e.stderr:
            log('borg stderr:', indent(e.stderr), sep='\n')
        else:
            log('borg stderr: ❬empty❭')
        codicil = None
        if e.stderr:
            if 'previously located at' in e.stderr:
                codicil = dedent(f'''
                    If repository was intentionally relocated, re-run with --relocated:
                        emborg --relocated {cmd} ...
                ''', strip_nl='b')
            if 'Failed to create/acquire the lock' in e.stderr:
                codicil = dedent('''
                    If another Emborg or Borg process is using this repository,
                    please wait for it to finish.
                    Perhaps you still have an archive mounted?
                    If so, use ‘emborg umount’ to unmount it.
                    Perhaps a previous run was killed or terminated with an error?
                    If so, use ‘emborg breaklock’ to clear the lock.
                ''', strip_nl='b')

            if 'Mountpoint must be a writable directory' in e.stderr:
                codicil = 'Perhaps an archive is already mounted there?'

        e.reraise(culprit=cull((cmd, self.config_name)), codicil=codicil)

    # destination() {{{2
    def destination(self, archive=None):
        if archive is True:
            archive = self.value("archive")
            if not archive:
                raise Error("setting value not available.", culprit="archive")
        if archive:
            return f"{self.repository!s}::{archive}"
        return self.repository

    # get_roots() {{{2
    def get_roots(self):
        try:
            # run borg_options('create') to populate settings.roots
            self.borg_options('create', None, (), False)
            return [str(to_path(self.working_dir, r)) for r in self.roots]
        except Error:
            return []


    # is_config() {{{2
    def is_first_config(self):
        return self.config_name == self.configs[0]

    def is_last_config(self):
        return self.config_name == self.configs[-1]

    # get attribute {{{2
    def __getattr__(self, name):
        return self.settings.get(name)

    # iterate through settings {{{2
    def __iter__(self):
        for key in sorted(self.settings.keys()):
            yield key, self.settings[key]

    # enter {{{2
    def __enter__(self):
        if not self.config_name:
            # this command does not require config
            return self

        self.borg_passcode_env_var_set_by_emborg = None

        # resolve src directories
        self.src_dirs = self.as_paths("src_dirs", resolve=False)

        # set repository
        repository = self.value("repository")
        if ":" not in repository:
            # is a local repository
            repository = to_path(repository)
            if not repository.is_absolute():
                raise Error(
                    "local repository must be specified using an absolute path.",
                    culprit=repository,
                )
        self.repository = repository

        # default archive if not given
        if "archive" not in self.settings:
            if "prefix" not in self.settings:
                self.settings["prefix"] = "{host_name}-{user_name}-{config_name}-"
            self.settings["archive"] = self.prefix + "{{now}}"

        # assure that prefix does not contain {{now}}
        if "prefix" in self.settings:
            match = re.search(
                r'{{\s*((?:utc)?now)\s*[:}]',
                self.settings["prefix"],
                re.I
            )
            if match:
                bad_key = '{{' + match.group(1) + '}}'
                raise Error(f'prefix setting must not contain {bad_key}.')

        # resolve other files and directories
        data_dir = to_path(DATA_DIR)
        if not data_dir.exists():
            # data dir does not exist, create it
            data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.date_file = data_dir / self.resolve('DATE_FILE', DATE_FILE)
        self.data_dir = data_dir

        # perform locking
        lockfile = self.lockfile = data_dir / self.resolve('LOCK_FILE', LOCK_FILE)
            # This must be outside if statement because of breaklock command.
            # It want to remove lock file even though it does not require exclusivity.

        if self.requires_exclusivity:
            # check for existence of lockfile
            if lockfile.exists():
                report = True
                try:
                    # check to see if the process is still running
                    lock_contents = lockfile.read_text()
                    pid = None
                    for l in lock_contents.splitlines():
                        name, _, value = l.partition("=")
                        if name.strip().lower() == "pid":
                            pid = int(value.strip())
                    assert pid > 0
                    os.kill(pid, 0)     # does not actually kill the process
                except ProcessLookupError as e:
                    if e.errno == errno.ESRCH:
                        report = False  # process no longer exists
                except Exception as e:
                    log("garbled lock file:", e)

                if report:
                    raise Error(f"currently running (see {lockfile} for details).")

            # create lockfile
            now = arrow.now()
            pid = os.getpid()
            lockfile.write_text(
                dedent(f"""
                    started = {now!s}
                    pid = {pid}
                """).lstrip()
            )

        # open logfile
        # do this after checking lock so we do not overwrite logfile
        # of emborg process that is currently running
        self.logfile = data_dir / self.resolve('LOG_FILE', LOG_FILE)
        log_command = self.log_command and "no-log" not in self.emborg_opts
        if log_command:
            self.prev_logfile = data_dir / self.resolve('PREV_LOG_FILE', PREV_LOG_FILE)
            rm(self.prev_logfile)
            if self.logfile.exists():
                mv(self.logfile, self.prev_logfile)
            get_informer().set_logfile(self.logfile)

        log("working directory:", self.working_dir)
        return self

    # exit {{{2
    def __exit__(self, exc_type, exc_val, exc_tb):

        # flush stdout
        print(end='', flush=True)

        # delete lockfile
        if self.requires_exclusivity:
            self.lockfile.unlink()

        # run the run_after_borg commands
        if self.borg_ran:
            self.run_user_commands('run_after_borg')
