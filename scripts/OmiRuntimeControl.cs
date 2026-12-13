// Compiled inside the existing OMI launcher, never a standalone lifecycle service.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

namespace Omi.RuntimeControl {
    // A component of the mutex-owning Launcher, not another service/watchdog.
    // Owns only the launch supervisor. Python remains the sole Native supervisor.
    internal sealed class ExecutionComponent {
        readonly object gate = new object();
        readonly string repo, state, python, arguments, preference;
        readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = 65536 };
        readonly Process owner = Process.GetCurrentProcess();
        Process process;
        Process supervisor, nativeShim, native;
        string startup, stopRequest, desired = "OFFLINE";
        bool keepOnline, closing, attempted, spawnUnknown;

        internal ExecutionComponent(string root, string stateRoot, string interpreter, string fixedArguments, string setting) {
            repo = root; state = stateRoot; python = interpreter; arguments = fixedArguments; preference = setting;
            // Missing is opt-out; malformed/unreadable is UNKNOWN, never enabled.
            if (File.Exists(preference)) {
                var value = Read(preference);
                if (Text(value, "schema") != "omi.launcher.execution-preference.v1" ||
                    !value.ContainsKey("keep_online") || !(value["keep_online"] is bool))
                    throw new IOException("EXECUTION_PREFERENCE_INVALID");
                keepOnline = (bool)value["keep_online"];
            }
        }
        static string Text(Dictionary<string,object> value, string key) {
            return value.ContainsKey(key) ? Convert.ToString(value[key], System.Globalization.CultureInfo.InvariantCulture) : null;
        }
        Dictionary<string,object> Read(string path) {
            using (var file = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete)) {
                if (file.Length > 65536) throw new IOException("EXECUTION_RECEIPT_INVALID");
                using (var reader = new StreamReader(file, Encoding.UTF8)) return json.Deserialize<Dictionary<string,object>>(reader.ReadToEnd());
            }
        }
        void Write(string path, object value) {
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            var temp = path + "." + Guid.NewGuid().ToString("N") + ".tmp";
            using (var file = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                var bytes = Encoding.UTF8.GetBytes(json.Serialize(value)); file.Write(bytes, 0, bytes.Length); file.Flush(true);
            }
            if (File.Exists(path)) File.Replace(temp, path, null); else File.Move(temp, path);
        }
        void Preference(bool enabled) {
            Write(preference, new Dictionary<string,object> {{"schema", "omi.launcher.execution-preference.v1"}, {"keep_online", enabled}});
            keepOnline = enabled;
        }
        internal static bool LeasesFree(string state) {
            foreach (var name in new[] {"launch-supervisor.owner", "native-session.owner"}) {
                var path = Path.Combine(state, name);
                if (!File.Exists(path)) continue;
                using (var file = new FileStream(path, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite)) {
                    file.Lock(0, 1); file.Unlock(0, 1);
                }
            }
            return true;
        }
        bool LeasesFree() { return LeasesFree(state); }
        Dictionary<string,object> BoundReceipt() {
            var value = Read(Path.Combine(state, "startup-" + startup + ".json"));
            if (Text(value, "startup_id") != startup || Text(value, "owner_pid") != owner.Id.ToString() ||
                Text(value, "owner_created") != owner.StartTime.ToUniversalTime().ToFileTimeUtc().ToString())
                throw new IOException("EXECUTION_RECEIPT_IDENTITY_MISMATCH");
            return value;
        }
        Process Retain(Process retained, int pid, Process parent, string interpreter) {
            if (retained != null && retained.Id == pid && !retained.HasExited) return retained;
            if (retained != null && !retained.HasExited) throw new IOException("EXECUTION_GENERATION_STILL_ACTIVE");
            var candidate = Process.GetProcessById(pid);
            try {
                var handle = candidate.Handle;
                var baseImage = interpreter;
                var cfg = Path.Combine(Path.GetDirectoryName(Path.GetDirectoryName(interpreter)), "pyvenv.cfg");
                if (File.Exists(cfg)) foreach (var line in File.ReadAllLines(cfg))
                    if (line.StartsWith("executable = ", StringComparison.Ordinal)) baseImage = line.Substring(13).Trim();
                if (parent.HasExited || candidate.HasExited || candidate.StartTime.ToUniversalTime() < parent.StartTime.ToUniversalTime() ||
                    (pid != parent.Id && ProcessEvidence.ParentId(pid) != parent.Id) ||
                    (!String.Equals(candidate.MainModule.FileName, interpreter, StringComparison.OrdinalIgnoreCase) &&
                     !String.Equals(candidate.MainModule.FileName, baseImage, StringComparison.OrdinalIgnoreCase)))
                    throw new IOException("EXECUTION_PROCESS_LINEAGE_MISMATCH");
                if (retained != null) retained.Dispose();
                return candidate;
            } catch { candidate.Dispose(); throw; }
        }
        internal Dictionary<string,object> Status() {
            lock (gate) {
                var result = new Dictionary<string,object> {
                    {"schema", "omi.launcher.execution.v1"}, {"desired", desired}, {"keep_online", keepOnline},
                    {"startup_id", startup}, {"stop_request_id", stopRequest}, {"state", "UNKNOWN"},
                    {"reason", "EXECUTION_OWNER_UNVERIFIED"}, {"supervisor_pid", null},
                    {"broker_connection", "CHECK_NATIVE_STATUS"}, {"strategy_effects", false},
                    {"launcher_pid", owner.Id}, {"observed_at", DateTime.UtcNow.ToString("o")}
                };
                try {
                    if (spawnUnknown) return result;
                    if (process == null) {
                        if (LeasesFree()) { result["state"] = "STOPPED"; result["reason"] = "NO_OWNED_SUPERVISOR"; }
                        return result;
                    }
                    var value = BoundReceipt();
                    result["supervisor_pid"] = value.ContainsKey("supervisor_pid") ? value["supervisor_pid"] : null;
                    result["spawn_pid"] = process.Id;
                    if (process.HasExited) {
                        if (Text(value, "status") == "STOPPED" && Text(value, "owner_released") == "True" && LeasesFree() &&
                            (supervisor == null || supervisor.HasExited) && (native == null || native.HasExited) &&
                            (nativeShim == null || nativeShim.HasExited)) {
                            result["state"] = "STOPPED"; result["reason"] = "OWNED_EXIT_AND_LEASES_RELEASED";
                        } else result["reason"] = "SUPERVISOR_EXIT_UNCONFIRMED";
                        return result;
                    }
                    DateTime observed;
                    if (!DateTime.TryParse(Text(value, "observed_at"), null, System.Globalization.DateTimeStyles.RoundtripKind, out observed) ||
                        observed.ToUniversalTime() > DateTime.UtcNow.AddSeconds(1) ||
                        (DateTime.UtcNow - observed.ToUniversalTime()).TotalSeconds > 5) {
                        result["reason"] = "EXECUTION_RECEIPT_STALE"; return result;
                    }
                    var status = Text(value, "status");
                    supervisor = Retain(supervisor, Int32.Parse(Text(value, "supervisor_pid")), process, python);
                    // A retained gateway can be serving the Desk between sessions.
                    // Broker readiness is a separate, market-specific observation.
                    bool serving = status == "READY" || (status == "WAITING_WINDOW" &&
                        value.ContainsKey("service_ready") && Object.Equals(value["service_ready"], true) &&
                        value.ContainsKey("broker_ready") && Object.Equals(value["broker_ready"], false));
                    if (serving) {
                        var nativePython = Path.Combine(repo, ".venv-kgi", "Scripts", "python.exe");
                        nativeShim = Retain(nativeShim, Int32.Parse(Text(value, "child_launcher_pid")), supervisor, nativePython);
                        native = Retain(native, Int32.Parse(Text(value, "pid")), nativeShim, nativePython);
                        result["native_pid"] = native.Id;
                    }
                    result["lineage_attested"] = true;
                    result["state"] = desired == "OFFLINE" ? "STOPPING" :
                        serving ? "RUNNING" : status == "RECOVERING" ? "RECOVERING" :
                        status == "BLOCKED" ? "BLOCKED" : "STARTING";
                    result["reason"] = "SUPERVISOR_OBSERVED";
                    // This is process/startup evidence, not current broker ONLINE.
                    result["startup_status"] = status;
                    result["stop_acknowledged"] = stopRequest != null && Text(value, "stop_request_id") == stopRequest;
                } catch (FileNotFoundException) {
                    if (process != null && !process.HasExited) result["state"] = desired == "ONLINE" ? "STARTING" : "STOPPING";
                    result["reason"] = "EXECUTION_RECEIPT_NOT_YET_AVAILABLE";
                }
                catch { result["reason"] = "EXECUTION_OBSERVATION_UNAVAILABLE"; }
                return result;
            }
        }
        internal Dictionary<string,object> Start(bool explicitIntent) {
            lock (gate) {
                if (closing) throw new IOException("EXECUTION_OWNER_CLOSING");
                if (!explicitIntent && !keepOnline) return Status();
                if (process != null && !process.HasExited) {
                    // STOP wins; a later explicit Start must observe STOPPED first.
                    if (desired != "ONLINE") throw new IOException("EXECUTION_STOP_IN_PROGRESS");
                    return Status();
                }
                var prior = Status();
                if ((string)prior["state"] != "STOPPED") throw new IOException("EXECUTION_OWNER_UNVERIFIED");
                if (!explicitIntent && attempted) return prior; // one startup adoption, no watchdog
                if (!File.Exists(python)) throw new IOException("EXECUTION_INTERPRETER_MISSING");
                // Persist before spawn; a lost reply is never an automatic second login.
                if (explicitIntent) Preference(true);
                if (process != null) { process.Dispose(); process = null; }
                desired = "ONLINE"; startup = Guid.NewGuid().ToString("N"); stopRequest = null; attempted = true;
                var info = new ProcessStartInfo(python, arguments + " --startup-id " + startup +
                    " --owner-pid " + owner.Id + " --owner-created " + owner.StartTime.ToUniversalTime().ToFileTimeUtc()) {
                    WorkingDirectory = repo, UseShellExecute = false, CreateNoWindow = true,
                    WindowStyle = ProcessWindowStyle.Hidden, RedirectStandardInput = true,
                    RedirectStandardOutput = true, RedirectStandardError = true
                };
                // Bootstrap alone loads existing OMI config. No credentials in IPC/argv/logs.
                try {
                    process = Process.Start(info); var handle = process.Handle;
                    process.StandardInput.Close();
                    process.OutputDataReceived += delegate { }; process.ErrorDataReceived += delegate { };
                    process.BeginOutputReadLine(); process.BeginErrorReadLine();
                } catch { spawnUnknown = true; throw new IOException("EXECUTION_START_UNCONFIRMED"); }
                return Status();
            }
        }
        internal Dictionary<string,object> Stop(bool explicitIntent) {
            lock (gate) {
                // Manual Stop is durable even while connecting/recovering. Exit only
                // suspends this owner; next normal Launcher adopts the preference.
                if (explicitIntent) Preference(false);
                desired = "OFFLINE";
                if (startup != null && (process == null || !process.HasExited)) {
                    if (stopRequest == null) stopRequest = Guid.NewGuid().ToString("N");
                    Write(Path.Combine(state, "supervisor-stop-" + startup + ".json"),
                        new Dictionary<string,object> {{"startup_id", startup}, {"request_id", stopRequest}, {"desired", "OFFLINE"}});
                }
                return Status();
            }
        }
        internal bool PrepareExit(int milliseconds) {
            lock (gate) { closing = true; Stop(false); }
            var watch = Stopwatch.StartNew();
            do {
                if ((string)Status()["state"] == "STOPPED") return true;
                Thread.Sleep(50);
            } while (watch.ElapsedMilliseconds < milliseconds);
            lock (gate) { closing = false; }
            return false; // no kill, no disposal-as-stop
        }
        internal Dictionary<string,object> PrepareUpdate() {
            lock (gate) {
                var value = Status();
                bool ready = (string)value["state"] == "STOPPED" && !keepOnline;
                if (ready) closing = true; // No concurrent Start after updater admission.
                value["update_prepared"] = ready;
                return value;
            }
        }
    }
    public static class ProcessEvidence {
        [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
        struct Entry {
            public uint size, usage, pid; public UIntPtr heap; public uint module, threads, parent;
            public int priority; public uint flags;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 260)] public string image;
        }
        [DllImport("kernel32.dll", SetLastError = true)] static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint pid);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool Process32FirstW(IntPtr snapshot, ref Entry entry);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)] static extern bool Process32NextW(IntPtr snapshot, ref Entry entry);
        [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
        public static int ParentId(int pid) {
            var snapshot = CreateToolhelp32Snapshot(2, 0);
            if (snapshot == new IntPtr(-1)) throw new IOException("PROCESS_LINEAGE_UNAVAILABLE");
            try {
                var entry = new Entry(); entry.size = (uint)Marshal.SizeOf(entry);
                if (Process32FirstW(snapshot, ref entry)) do {
                    if (entry.pid == pid) return checked((int)entry.parent);
                } while (Process32NextW(snapshot, ref entry));
                throw new IOException("PROCESS_LINEAGE_UNAVAILABLE");
            } finally { CloseHandle(snapshot); }
        }
        [DllImport("shell32.dll", SetLastError = true)]
        static extern IntPtr CommandLineToArgvW([MarshalAs(UnmanagedType.LPWStr)] string command, out int count);
        [DllImport("kernel32.dll")]
        static extern IntPtr LocalFree(IntPtr value);
        public static string[] Arguments(string command) {
            int count;
            var pointer = CommandLineToArgvW(command, out count);
            if (pointer == IntPtr.Zero) throw new IOException("COMMAND_EVIDENCE_INVALID");
            try {
                var result = new string[count];
                for (int i = 0; i < count; i++) result[i] = Marshal.PtrToStringUni(Marshal.ReadIntPtr(pointer, i * IntPtr.Size));
                return result;
            } finally { LocalFree(pointer); }
        }
    }
    // A report from the pinned Backend, not an all-writer/approval capability.
    public sealed class BackendPreflight {
        public string schema;
        public bool runtime_started;
        public string registered_drain_state;
        public bool all_writers_drained;
        public int unknown_writer_count;
    }
    public sealed class Identity {
        public int pid;
        public string created_at;
        public string attestation = "PROCESS_IDENTITY";
    }
    // Historical receipt decoding only; never creates execution authority.
    public sealed class LocalApproval {
        public string decision;
        public string expires_at;
        public string issuer = "launcher_local_ui";
        public string consumed_at;
    }
    // Safe owner observations. Lifecycle still rechecks its retained native gates.
    public sealed class RecoveryFenceObservation {
        public string terminal_receipt = "UNKNOWN";
        public bool? no_effects;
        public bool? worker_settled;
        public bool? worker_not_dispatched;
        public bool? owner_attested;
        public string retained_generation = "UNKNOWN";
        public string admission = "UNKNOWN";
    }
    public sealed class OperationDiagnostics {
        public string request_id;
        public string observed_at;
        public string phase = "UNKNOWN";
        public string failed_phase;
        public string failure_code;
        public string error_type;
        public string stop_outcome = "UNKNOWN";
        public string migration_outcome = "UNKNOWN";
        public string worker_outcome = "UNKNOWN";
        public string worker_phase = "UNKNOWN";
        public string worker_failed_phase;
        public string worker_failure_code;
        public string worker_error_type;
        public string successor_outcome = "UNKNOWN";
        public string schema_revision_observed;
        public string schema_revision_basis = "UNKNOWN";
        public string schema_revision_observed_at;
        public RecoveryFenceObservation recovery_fence = new RecoveryFenceObservation();
        public string next_action = "ReadOperation_then_reconcile_retained_generation";
        public bool observation_only { get { return true; } }
        static readonly HashSet<string> failures = new HashSet<string>(StringComparer.Ordinal) {
            "BACKEND_START_OWNER_NOT_ATTESTED", "FIXED_ENDPOINT_CHANGED", "SOURCE_ADOPTION_NOT_ATTESTED",
            "CONTROLLER_UNAVAILABLE",
            "FIXED_LAUNCHER_INVOCATION_REQUIRED", "FIXED_LAUNCHER_SCRIPT_REQUIRED", "FIXED_LAUNCHER_EXECUTABLE_REQUIRED",
            "LAUNCHER_MUTEX_OWNER_UNVERIFIED", "LAUNCHER_PROCESS_UNVERIFIED", "LAUNCHER_IMAGE_UNVERIFIED",
            "LAUNCHER_COMMAND_LINE_UNVERIFIED", "OWNER_CHANNEL_MISMATCH",
            "SOURCE_DIGEST_UNKNOWN", "RESTART_SOURCE_CHANGED", "RESTART_COMPATIBILITY_NOT_ATTESTED",
            "SCHEMA_CONFIGURED_TARGET_UNAVAILABLE", "NO_CONFIGURED_TARGET", "SERVICE_OPERATION_IN_PROGRESS",
            "SCHEMA_MAINTENANCE_NO_REPLAY", "SCHEMA_MAINTENANCE_RECONCILIATION_REQUIRED", "SCHEMA_OWNER_AMBIGUOUS",
            "SCHEMA_FAILED_START_NOT_ATTESTED", "SCHEMA_RUNNING_OWNER_NOT_ATTESTED", "SCHEMA_GRACEFUL_EXIT_REQUIRED",
            "SCHEMA_ADMISSION_NOT_ATTESTED", "SCHEMA_SOURCE_CHANGED", "SCHEMA_WORKER_HANDSHAKE_FAILED",
            "SCHEMA_ADMISSION_LOST", "SCHEMA_APPLY_UNCONFIRMED", "PREVIOUS_EXACT_STOP_NOT_ATTESTED",
            "BACKEND_START_NO_REPLAY", "BACKEND_START_RETIREMENT_REQUIRED", "BACKEND_START_UNCONFIRMED",
            "BACKEND_START_READINESS_UNCONFIRMED", "BACKEND_START_IDENTITY_UNCONFIRMED", "RESTART_RELEASE_NOT_ADOPTED",
            "FIXED_PORT_NOT_FREE", "FIXED_PORT_NOT_BINDABLE", "PORT_OBSERVATION_UNAVAILABLE",
            "FAILED_START_PROCESS_OBSERVATION_UNKNOWN", "FAILED_START_OTHER_BACKEND_PRESENT",
            "FAILED_START_RECOVERY_REPLAY", "FAILED_START_RECOVERY_NOT_ATTESTED", "OWNED_START_UNKNOWN",
            "OWNED_START_EXIT_CONFIRMED", "ABSOLUTE_PATH_REQUIRED", "PATH_ALIAS_REFUSED",
            "CANONICAL_SCHEMA_LOCK_REQUIRED", "SCHEMA_LOCK_BUSY", "KNOWN_BEHIND_REVISION_REQUIRED",
            "KNOWN_REVISION_REQUIRED", "MIGRATION_COMMITTED_HEAD_UNCONFIRMED",
            "BACKUP_SOURCE_MISMATCH", "RESTORE_COPY_HASH_MISMATCH", "RESTORE_COPY_CHECK_FAILED",
            "BACKUP_FAILED", "BACKUP_READBACK_FAILED",
            "SCHEMA_BACKUP_TIMEOUT", "SCHEMA_RESTORE_TIMEOUT", "SCHEMA_MIGRATION_TIMEOUT", "SCHEMA_QUERY_INTERRUPTED",
            "MAINTENANCE_SOURCE_OR_LEASE_CHANGED", "MIGRATION_INTEGRITY_FAILED", "MIGRATION_TRANSACTION_OR_HEAD_LOST",
            "SQLITE_TARGET_UNSUPPORTED", "SQLITE_TARGET_ALIAS", "SQLITE_TARGET_NOT_LOCAL_FIXED_DISK",
            "MAINTENANCE_CONNECTION_TARGET_MISMATCH", "US_EOD_OBLIGATION_INDEX_DEFINITION_MISMATCH",
            "SCHEMA_MAINTENANCE_FAILED", "UNCLASSIFIED_FAILURE"
        };
        public static string FailureCode(Exception error) {
            string code = "UNCLASSIFIED_FAILURE";
            for (int depth = 0; error != null && depth < 8; depth++, error = error.InnerException)
                if (failures.Contains(error.Message)) code = error.Message;
            return code;
        }
        public static string Safe(string value, string vocabulary, string fallback) {
            return value != null && Array.IndexOf(vocabulary.Split('|'), value) >= 0 ? value : fallback;
        }
        public static string ErrorType(string value) {
            return Safe(value, "RuntimeException|MethodInvocationException|IOException|UnauthorizedAccessException|InvalidOperationException|ArgumentException|TimeoutException|Win32Exception|RuntimeError|OperationalError|IntegrityError|OSError|PermissionError|TimeoutError|ValueError|UNKNOWN", "UNKNOWN");
        }
        public static string Revision(string value) {
            return value != null && System.Text.RegularExpressions.Regex.IsMatch(value, @"\A[0-9]{8}_[0-9]{4}\z") ? value : null;
        }
        public static OperationDiagnostics Sanitize(OperationDiagnostics value, string requestId) {
            Guid parsed;
            if (value == null || value.request_id != requestId || !Guid.TryParseExact(requestId, "D", out parsed)) return null;
            const string phases = "INTENT|ADMISSION|POST_STOP_OWNER_CHECK|POST_STOP_RELEASE_CHECK|APPLY_STOPPED|STARTING_ONCE|COMPLETE|FAILED|BEFORE_START|CONFIGURED_TARGET|EXCLUSIVE|BACKUP|RESTORE_VERIFY|BACKUP_VERIFIED|MIGRATING|COMMITTING|COMMITTED|AT_HEAD|UNKNOWN";
            value.phase = Safe(value.phase, phases, "UNKNOWN");
            value.failed_phase = Safe(value.failed_phase, phases, null);
            value.failure_code = value.failure_code == null ? null : (failures.Contains(value.failure_code) ? value.failure_code : "UNCLASSIFIED_FAILURE");
            value.error_type = value.error_type == null ? null : ErrorType(value.error_type);
            value.stop_outcome = Safe(value.stop_outcome, "stopped|forced_stopped|blocked|unknown|NOT_ATTEMPTED|PREVIOUSLY_STOPPED|UNKNOWN", "UNKNOWN");
            value.migration_outcome = Safe(value.migration_outcome, "NOT_ATTEMPTED|NOT_NEEDED|COMMITTED|FAILED_TRANSACTION_REQUIRES_INSPECTION|UNKNOWN", "UNKNOWN");
            value.worker_outcome = Safe(value.worker_outcome, "NOT_ATTEMPTED|SETTLED|UNCONFIRMED|UNKNOWN", "UNKNOWN");
            value.worker_phase = Safe(value.worker_phase, phases, "UNKNOWN");
            value.worker_failed_phase = Safe(value.worker_failed_phase, phases, null);
            value.worker_failure_code = value.worker_failure_code == null ? null : (failures.Contains(value.worker_failure_code) ? value.worker_failure_code : "UNCLASSIFIED_FAILURE");
            value.worker_error_type = value.worker_error_type == null ? null : ErrorType(value.worker_error_type);
            value.successor_outcome = Safe(value.successor_outcome, "NOT_ATTEMPTED|STARTING|VERIFIED|FAILED_UNCONFIRMED|ATTEMPTED_UNCONFIRMED|UNKNOWN", "UNKNOWN");
            value.schema_revision_observed = Revision(value.schema_revision_observed);
            value.schema_revision_basis = Safe(value.schema_revision_basis, "CHECK_START|WORKER_BEFORE|WORKER_COMMITTED|WORKER_AT_HEAD|UNKNOWN", "UNKNOWN");
            DateTime observed;
            value.observed_at = value.observed_at != null && value.observed_at.Length <= 40 && DateTime.TryParse(value.observed_at, out observed)
                ? observed.ToUniversalTime().ToString("o") : null;
            value.schema_revision_observed_at = value.schema_revision_observed_at != null && value.schema_revision_observed_at.Length <= 40 &&
                DateTime.TryParse(value.schema_revision_observed_at, out observed) ? observed.ToUniversalTime().ToString("o") : null;
            if (value.schema_revision_observed == null) { value.schema_revision_basis = "UNKNOWN"; value.schema_revision_observed_at = null; }
            value.recovery_fence = value.recovery_fence ?? new RecoveryFenceObservation();
            value.recovery_fence.terminal_receipt = Safe(value.recovery_fence.terminal_receipt, "MATCHED|UNCONFIRMED|UNKNOWN", "UNKNOWN");
            value.recovery_fence.admission = Safe(value.recovery_fence.admission, "RECHECK_REQUIRED|RECONCILIATION_REQUIRED|UNKNOWN", "UNKNOWN");
            value.recovery_fence.retained_generation = Safe(value.recovery_fence.retained_generation, "EXACT_EXIT|UNKNOWN", "UNKNOWN");
            value.next_action = Safe(value.next_action, "Status|CheckStart_then_new_UUID_with_retained_generation|ReadOperation_and_Plan_then_reconcile_worker_and_generation|ReadOperation_then_reconcile_retained_generation|Status_then_CheckStart_configured_target_diagnostics", "ReadOperation_then_reconcile_retained_generation");
            return value;
        }
    }
    public sealed class Receipt {
        public string schema = "omi.runtime-control.v1";
        public string request_id;
        public string action = "RestartBackend";
        public string actor;
        public Identity requester;
        public string confirmation;
        public string intent_consumed_at;
        public string stop_outcome;
        public string migration_outcome;
        public string successor_outcome;
        public string next_action;
        public string state;
        public string reason;
        public string owner_id;
        public Identity before;
        public Identity after;
        public string updated_at;
        public string loaded_release_identity = "UNATTESTED";
        public string application_release_id;
        public string preflight_stage;
        public string rearm_evidence;
        public Dictionary<string,object> stop_evidence;
        public string recovery_state;
        public BackendPreflight backend_preflight;
        public Identity backend_preflight_identity;
        public string[] blockers;
        public LocalApproval local_approval;
        public OperationDiagnostics diagnostics;
        // Fresh same-owner observation, never persisted or substituted for the
        // consumed operation's historical terminal result.
        public OperationDiagnostics reconciliation;
    }
    public sealed class Controller : IDisposable {
        const int Limit = 16384;
        const int Capacity = 2048;
        readonly object gate = new object();
        readonly string directory;
        readonly string tokenHash;
        readonly string pipeName;
        readonly Queue<string> pending = new Queue<string>();
        ExecutionComponent execution;
        string executionState;
        readonly HashSet<string> executionStarts = new HashSet<string>();
        public void EnableExecution(string repo) {
            lock (gate) {
                if (execution != null) throw new IOException("EXECUTION_ALREADY_CONFIGURED");
                executionState = Path.Combine(repo, "data", "execution-runtime");
                execution = new ExecutionComponent(repo, executionState,
                    Path.Combine(repo, ".venv", "Scripts", "python.exe"),
                    "-B -m execution_runtime.launch --connect --supervise", Path.Combine(directory, "settings", "execution-preference.json"));
                execution.Start(false);
            }
        }
        public string LocalExecution(string action) {
            lock (gate) {
                if (execution == null) {
                    if (action == "ExecutionPrepareUpdate" && PrepareExecutionExit(0))
                        return "{\"schema\":\"omi.launcher.execution.v1\",\"state\":\"STOPPED\",\"update_prepared\":true}";
                    throw new IOException("EXECUTION_OWNER_UNAVAILABLE");
                }
                return json.Serialize(action == "ExecutionStart" ? execution.Start(true) :
                    action == "ExecutionStop" ? execution.Stop(true) :
                    action == "ExecutionPrepareUpdate" ? execution.PrepareUpdate() :
                    action == "ExecutionStatus" ? execution.Status() : throwInvalidExecution());
            }
        }
        static Dictionary<string,object> throwInvalidExecution() { throw new ArgumentException("INVALID_EXECUTION_ACTION"); }
        public bool PrepareExecutionExit(int milliseconds) {
            lock (gate) {
                // Constructor failure precedes every spawn. Never lock a research
                // owner in merely because a non-secret preference was malformed.
                try { return execution != null ? execution.PrepareExit(milliseconds) :
                    executionState == null || ExecutionComponent.LeasesFree(executionState); }
                catch { return false; }
            }
        }
        public static bool ExecutionLeasesFree(string repo) {
            return ExecutionComponent.LeasesFree(Path.Combine(repo, "data", "execution-runtime"));
        }
        readonly ManualResetEvent listening = new ManualResetEvent(false);
        readonly JavaScriptSerializer json = new JavaScriptSerializer { MaxJsonLength = Limit, RecursionLimit = 16 };
        readonly SecurityIdentifier sid = WindowsIdentity.GetCurrent().User;
        readonly HashSet<string> states = new HashSet<string> { "accepted", "running", "succeeded", "failed", "blocked", "unknown" };
        readonly HashSet<string> reasons = new HashSet<string> {
            "ACCEPTED", "RUNNING", "SUCCEEDED", "NOT_FOUND", "OWNER_MISMATCH", "OWNER_NOT_ATTESTED",
            "OWNER_APPROVAL_REQUIRED", "ALL_WRITERS_DRAIN_UNAVAILABLE", "GRACEFUL_TRANSPORT_UNAVAILABLE",
            "CONTROLLER_RECOVERED_NO_REPLAY", "LIFECYCLE_FAILED", "NEW_IDENTITY_NOT_ATTESTED",
            "READINESS_NOT_ATTESTED", "SOURCE_ADOPTION_NOT_ATTESTED", "STORE_UNAVAILABLE", "BUSY",
            "BACKEND_PREFLIGHT_NOT_ATTESTED", "WRITER_ADMISSION_NOT_ATTESTED", "SAFE_START_UNAVAILABLE",
            "OWNED_BOOTSTRAP_REQUIRED", "APPROVAL_DENIED", "NONTERMINAL_WRITER_PREFLIGHT_UNAVAILABLE", "PREFLIGHT_REARMED",
            "RESTART_SOURCE_CHANGED", "RESTART_ABORT_PROTOCOL_UNAVAILABLE", "RESTART_COMPATIBILITY_NOT_ATTESTED",
            "SCHEMA_CONFIGURED_TARGET_UNAVAILABLE", "SOURCE_DIGEST_UNKNOWN", "RECEIPT_STORE_CAPACITY_REACHED"
        };
        volatile bool stopping;
        Thread thread;
        NamedPipeServerStream pipe;
        string snapshot;
        DateTime published;
        Identity backend;
        bool ownerAttested;
        string active;
        // In-memory provenance is minted only after authenticated Dispatch persists
        // accepted. Neither historical receipt loading nor public reads recreate it.
        string authenticatedIntent;
        string takenIntent;
        Process authenticatedCaller;
        Identity authenticatedCallerIdentity;
        string authenticatedAction;
        Omi.OwnedShutdown.LifecycleDeadline operationDeadline;
        public string OwnerId { get; private set; }

        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool GetNamedPipeClientProcessId(Microsoft.Win32.SafeHandles.SafePipeHandle pipe, out uint pid);
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool GetNamedPipeServerProcessId(Microsoft.Win32.SafeHandles.SafePipeHandle pipe, out uint pid);

        // Read-only observation for the one-shot updater. It cannot queue work.
        public static string ReadOwnerStatus(string name, Process owner) {
            return RequestOwner(name, owner, "{\"action\":\"Status\",\"request_id\":\"\",\"expected_owner_id\":\"\",\"token\":\"\"}");
        }
        // Bounded client used by the existing local adapter, with retained server
        // PID/creation handle. No HTTP, process discovery, shell or fallback.
        public static string RequestOwner(string name, Process owner, string message) {
            if (Encoding.UTF8.GetByteCount(message) >= Limit || message.IndexOf('\n') >= 0)
                throw new ArgumentException("INVALID_REQUEST");
            if (owner.Handle == IntPtr.Zero || owner.HasExited) throw new IOException("OWNER_NOT_ATTESTED");
            using (var client = new NamedPipeClientStream(".", name, PipeDirection.InOut, PipeOptions.Asynchronous)) {
                client.Connect(500);
                uint pid;
                if (owner.HasExited || !GetNamedPipeServerProcessId(client.SafePipeHandle, out pid) || pid != owner.Id)
                    throw new IOException("UPDATE_SUCCESSOR_OWNER_MISMATCH");
                var payload = Encoding.UTF8.GetBytes(message + "\n");
                var write = client.BeginWrite(payload, 0, payload.Length, null, null);
                using (var wait = write.AsyncWaitHandle) {
                    if (!wait.WaitOne(500)) throw new IOException("UPDATE_STATUS_TIMEOUT");
                    client.EndWrite(write);
                }
                var buffer = new byte[Limit]; int length = 0;
                var watch = Stopwatch.StartNew();
                while (length < Limit && watch.ElapsedMilliseconds < 1500) {
                    var read = client.BeginRead(buffer, length, Limit - length, null, null);
                    using (var wait = read.AsyncWaitHandle) {
                        if (!wait.WaitOne(Math.Max(0, 1500 - (int)watch.ElapsedMilliseconds))) break;
                        var count = client.EndRead(read);
                        if (count == 0) break;
                        length += count;
                    }
                    if (buffer[length - 1] == 10 && !owner.HasExited) return Encoding.UTF8.GetString(buffer, 0, length);
                }
                throw new IOException("UPDATE_STATUS_UNCONFIRMED");
            }
        }

        public static string[] UnavailableRestartGates() {
            // Implementation gaps, not mutable flags or reported capabilities.
            return new[] { "WRITER_ADMISSION_NOT_ATTESTED", "ALL_WRITERS_DRAIN_UNAVAILABLE",
                "GRACEFUL_TRANSPORT_UNAVAILABLE", "SAFE_START_UNAVAILABLE",
                "READINESS_NOT_ATTESTED", "SOURCE_ADOPTION_NOT_ATTESTED" };
        }
        Process PipeClient(NamedPipeServerStream server) {
            Process process = null;
            try {
                uint pid, retainedPid;
                if (!GetNamedPipeClientProcessId(server.SafePipeHandle, out pid)) return null;
                process = Process.GetProcessById(checked((int)pid));
                if (process.Handle == IntPtr.Zero || process.HasExited ||
                    !GetNamedPipeClientProcessId(server.SafePipeHandle, out retainedPid) || pid != retainedPid)
                    throw new IOException("PIPE_CLIENT_NOT_ATTESTED");
                return process;
            } catch { if (process != null) process.Dispose(); return null; }
        }
        Identity ClientIdentity(Process process) {
            try {
                if (process == null || process.Handle == IntPtr.Zero || process.HasExited) return null;
                return new Identity { pid = process.Id, created_at = process.StartTime.ToUniversalTime().ToString("o") };
            } catch { return null; }
        }
        void ReleaseCaller() {
            if (authenticatedCaller != null) authenticatedCaller.Dispose();
            authenticatedCaller = null; authenticatedCallerIdentity = null; authenticatedAction = null;
        }
        static string Confirmation(string action) {
            switch (action) {
                case "RestartBackend": return "restart_backend";
                case "StartBackend": return "start_backend";
                case "RecoverFailedStart": return "recover_failed_start";
                case "SchemaUpgrade": return "upgrade_schema";
                default: return null;
            }
        }
        bool SameIdentity(Identity left, Identity right) {
            return ValidIdentity(left) && ValidIdentity(right) && left.pid == right.pid
                && left.created_at == right.created_at;
        }
        bool ValidPreflight(BackendPreflight report) {
            return report != null && report.schema == "omi.restart-preflight.v1"
                && (report.registered_drain_state == "NOT_REQUESTED" || report.registered_drain_state == "REGISTERED_DRAINED"
                    || report.registered_drain_state == "INCOMPLETE" || report.registered_drain_state == "IN_PROGRESS"
                    || report.registered_drain_state == "UNKNOWN")
                && report.unknown_writer_count >= 0 && report.unknown_writer_count <= 1024;
        }
        BackendPreflight ParsePreflight(string value) {
            if (value == null || value.Length > 1024) return null;
            try {
                var fields = json.Deserialize<Dictionary<string, object>>(value);
                if (fields == null || fields.Count != 5 || !fields.ContainsKey("schema")
                    || !fields.ContainsKey("registered_drain_state") || !fields.ContainsKey("runtime_started")
                    || !fields.ContainsKey("all_writers_drained") || !fields.ContainsKey("unknown_writer_count")
                    || !(fields["runtime_started"] is bool) || !(fields["all_writers_drained"] is bool)
                    || !(fields["unknown_writer_count"] is int)) return null;
                var report = json.Deserialize<BackendPreflight>(value);
                return ValidPreflight(report) ? report : null;
            } catch { return null; }
        }

        public Controller(string storeDirectory, string configuredTokenHash, string name) {
            directory = Path.GetFullPath(storeDirectory);
            pipeName = name;
            tokenHash = ValidTokenHash(configuredTokenHash) ? configuredTokenHash : null;
            OwnerId = Guid.NewGuid().ToString("D");
            PrepareStore();
            Recover();
        }

        void PrepareStore() {
            // Do not follow reparse points or repair an existing untrusted ACL.
            for (var node = new DirectoryInfo(directory); node != null; node = node.Parent)
                if (node.Exists && (node.Attributes & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("STORE_UNAVAILABLE");
            if (!Directory.Exists(directory)) {
                var security = new DirectorySecurity();
                security.SetOwner(sid);
                security.SetAccessRuleProtection(true, false);
                security.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl,
                    InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow));
                Directory.CreateDirectory(directory, security);
            }
            ValidateAcl(directory, true);
        }
        void ValidateAcl(string path, bool isDirectory) {
            if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0) throw new IOException("STORE_UNAVAILABLE");
            FileSystemSecurity acl = isDirectory ? (FileSystemSecurity)Directory.GetAccessControl(path) : File.GetAccessControl(path);
            if (!sid.Equals(acl.GetOwner(typeof(SecurityIdentifier)))) throw new IOException("STORE_UNAVAILABLE");
            bool own = false;
            foreach (FileSystemAccessRule rule in acl.GetAccessRules(true, true, typeof(SecurityIdentifier))) {
                if (rule.AccessControlType != AccessControlType.Allow) continue;
                if (!sid.Equals(rule.IdentityReference)) throw new IOException("STORE_UNAVAILABLE");
                if ((rule.FileSystemRights & FileSystemRights.FullControl) == FileSystemRights.FullControl) own = true;
            }
            if (!own) throw new IOException("STORE_UNAVAILABLE");
        }
        string Id(string id) { return Guid.ParseExact(id, "D").ToString("D"); }
        string ReceiptPath(string id) { return Path.Combine(directory, Id(id) + ".json"); }
        Receipt Unknown(string id, string reason) {
            return new Receipt { request_id = Id(id), state = "unknown", reason = reason, owner_id = OwnerId };
        }
        void Save(Receipt receipt) {
            ValidateAcl(directory, true);
            string target = ReceiptPath(receipt.request_id);
            string temp = Path.Combine(directory, Guid.NewGuid().ToString("N") + ".tmp");
            receipt.updated_at = DateTime.UtcNow.ToString("o");
            var bytes = Encoding.UTF8.GetBytes(json.Serialize(receipt));
            // Elevated Windows runner tokens otherwise give new files the
            // Administrators owner, which our exact-SID readback rejects.
            // Bind the private ACL at creation, before any receipt bytes exist.
            var security = new FileSecurity();
            security.SetOwner(sid);
            security.SetAccessRuleProtection(true, false);
            security.AddAccessRule(new FileSystemAccessRule(sid, FileSystemRights.FullControl, AccessControlType.Allow));
            try {
                using (var stream = new FileStream(temp, FileMode.CreateNew, FileSystemRights.Write, FileShare.None, 4096, FileOptions.WriteThrough, security)) {
                    stream.Write(bytes, 0, bytes.Length);
                    stream.Flush(true);
                }
                if (File.Exists(target)) { ValidateAcl(target, false); File.Replace(temp, target, null); }
                else File.Move(temp, target);
            } finally { if (File.Exists(temp)) File.Delete(temp); }
        }
        bool ValidIdentity(Identity identity) {
            DateTime parsed;
            return identity != null && identity.pid > 0 && identity.attestation == "PROCESS_IDENTITY"
                && identity.created_at != null && identity.created_at.Length <= 40
                && DateTime.TryParse(identity.created_at, out parsed);
        }
        static bool OfflineAction(string action) {
            return action == "StartBackend" || action == "RecoverFailedStart" || action == "SchemaUpgrade";
        }
        Receipt Read(string id) {
            string path = ReceiptPath(id);
            if (!File.Exists(path)) return Unknown(id, "NOT_FOUND");
            ValidateAcl(directory, true); ValidateAcl(path, false);
            if (new FileInfo(path).Length > Limit) throw new IOException("STORE_UNAVAILABLE");
            var value = json.Deserialize<Receipt>(File.ReadAllText(path, Encoding.UTF8));
            Guid owner;
            DateTime updated;
            if (value == null || value.schema != "omi.runtime-control.v1" || value.request_id != Id(id)
                || (value.action != "RestartBackend" && !OfflineAction(value.action)) || !states.Contains(value.state) || !reasons.Contains(value.reason)
                || (OfflineAction(value.action) && ((value.actor != "authenticated_pipe_client" && value.actor != "launcher_local_operator") || !ValidIdentity(value.requester)))
                || !Guid.TryParseExact(value.owner_id, "D", out owner) || !DateTime.TryParse(value.updated_at, out updated)
                || (value.loaded_release_identity != "UNATTESTED" && value.loaded_release_identity != "APPLICATION_SOURCE_SNAPSHOT")
                || (value.loaded_release_identity == "APPLICATION_SOURCE_SNAPSHOT" && !ValidTokenHash(value.application_release_id))
                || (value.before != null && !ValidIdentity(value.before)) || (value.after != null && !ValidIdentity(value.after))
                || (value.backend_preflight != null && (!ValidPreflight(value.backend_preflight)
                    || !SameIdentity(value.backend_preflight_identity, value.before)))
                || (value.backend_preflight == null && value.backend_preflight_identity != null))
                throw new IOException("STORE_UNAVAILABLE");
            if (value.blockers != null) {
                if (value.blockers.Length > 10) throw new IOException("STORE_UNAVAILABLE");
                foreach (var blocker in value.blockers) if (!reasons.Contains(blocker)) throw new IOException("STORE_UNAVAILABLE");
            }
            if (value.local_approval != null) {
                DateTime expires;
                if (value.local_approval.issuer != "launcher_local_ui"
                    || (value.local_approval.decision != "approved" && value.local_approval.decision != "denied")
                    || !DateTime.TryParse(value.local_approval.expires_at, out expires)) throw new IOException("STORE_UNAVAILABLE");
                DateTime consumed;
                if (value.local_approval.consumed_at != null && !DateTime.TryParse(value.local_approval.consumed_at, out consumed)) throw new IOException("STORE_UNAVAILABLE");
            }
            value.diagnostics = OperationDiagnostics.Sanitize(value.diagnostics, value.request_id);
            value.reconciliation = null;
            return value;
        }
        void Recover() {
            int count = 0;
            foreach (string path in Directory.EnumerateFiles(directory, "*.json")) {
                if (++count > Capacity) throw new IOException("STORE_UNAVAILABLE");
                var receipt = Read(Path.GetFileNameWithoutExtension(path));
                if (receipt.state == "accepted" || receipt.state == "running") {
                    receipt.state = "unknown"; receipt.reason = "CONTROLLER_RECOVERED_NO_REPLAY"; Save(receipt);
                }
            }
        }
        static bool ValidTokenHash(string value) {
            if (value == null || value.Length != 64) return false;
            foreach (char c in value) if (!(c >= '0' && c <= '9') && !(c >= 'a' && c <= 'f')) return false;
            return true;
        }
        bool Authorized(string token) {
            if (tokenHash == null || tokenHash.Length != 64 || token == null || token.Length != 64) return false;
            foreach (char c in token) if (!(c >= '0' && c <= '9') && !(c >= 'a' && c <= 'f')) return false;
            string actual;
            using (var sha = SHA256.Create()) actual = BitConverter.ToString(sha.ComputeHash(Encoding.ASCII.GetBytes(token))).Replace("-", "").ToLowerInvariant();
            int difference = 0;
            for (int i = 0; i < 64; i++) difference |= actual[i] ^ tokenHash[i];
            return difference == 0;
        }
        Dictionary<string, object> StoreObservation() {
            int count = 0;
            try {
                ValidateAcl(directory, true);
                foreach (var ignored in Directory.EnumerateFiles(directory, "*.json")) {
                    count++;
                    if (count >= Capacity) break;
                }
                return new Dictionary<string, object> {
                    {"state", count >= Capacity ? "FULL" : "AVAILABLE"}, {"count", count}, {"capacity", Capacity},
                    {"reason", count >= Capacity ? "RECEIPT_STORE_CAPACITY_REACHED" : null},
                    {"next_action", count >= Capacity ? "Preserve_receipts_then_operator_review_retention_design_no_retry" : null}
                };
            } catch {
                return new Dictionary<string, object> {{"state", "UNKNOWN"}, {"count", null}, {"capacity", Capacity},
                    {"reason", "STORE_UNAVAILABLE"}, {"next_action", "Reconcile_receipt_store_without_deleting_history"}};
            }
        }
        public void Publish(string statusJson, Identity ownedBackend, bool attested) {
            lock (gate) {
                if (statusJson.Length > Limit) throw new ArgumentException("RESPONSE_TOO_LARGE");
                var status = json.Deserialize<Dictionary<string, object>>(statusJson);
                foreach (var field in new[] { "last_operation", "schema_reconciliation" }) {
                    if (status.ContainsKey(field)) {
                        try {
                            var diagnostic = json.Deserialize<OperationDiagnostics>(json.Serialize(status[field]));
                            status[field] = OperationDiagnostics.Sanitize(diagnostic, diagnostic == null ? null : diagnostic.request_id);
                        } catch { status[field] = null; }
                    }
                }
                var restart = status.ContainsKey("restart") ? status["restart"] as Dictionary<string, object> : null;
                var store = StoreObservation();
                status["receipt_store"] = store;
                if (restart != null && store["reason"] != null) {
                    var blockers = new List<object>();
                    var existing = restart.ContainsKey("blockers") ? restart["blockers"] as System.Collections.IEnumerable : null;
                    if (existing != null) foreach (var item in existing) blockers.Add(item);
                    blockers.Add(store["reason"]);
                    restart["available"] = false; restart["reason"] = store["reason"];
                    restart["blockers"] = blockers; restart["next_action"] = store["next_action"];
                }
                // Writer/source/readiness observations are not admission authority.
                // The authenticated exact owned Backend may request bounded stop.
                // A locally started successor must retire accepted intent for
                // the previous Backend before it can receive a fresh request.
                // Running receipts belong to CompleteOwnedRestart instead.
                if (active != null) {
                    var receipt = Read(active);
                    if (receipt.action == "RestartBackend" && receipt.state == "accepted" && (!attested || !SameIdentity(receipt.before, ownedBackend))) {
                        receipt.state = "blocked"; receipt.reason = !attested || !SameIdentity(receipt.before, ownedBackend)
                            ? "OWNER_NOT_ATTESTED" : "ALL_WRITERS_DRAIN_UNAVAILABLE";
                        receipt.blockers = new[] { receipt.reason };
                        Save(receipt); active = null;
                    }
                }
                status["schema"] = "omi.runtime-control.v1"; status["owner_id"] = OwnerId;
                snapshot = json.Serialize(status);
                published = DateTime.UtcNow;
                backend = ownedBackend; ownerAttested = attested && ValidIdentity(ownedBackend);
            }
        }
        public string Dispatch(string message) { return Dispatch(message, null); }
        string Dispatch(string message, Process caller) {
            lock (gate) {
                try {
                    var fields = json.Deserialize<Dictionary<string, object>>(message);
                    if (fields == null) throw new ArgumentException();
                    foreach (var field in fields) if (field.Value != null && !(field.Value is string)) throw new ArgumentException();
                    var request = json.Deserialize<Dictionary<string, string>>(message);
                    var pipeClient = ClientIdentity(caller);
                    if (request == null || (request.Count != 4 && !(request.Count == 5 && (request.ContainsKey("backend_preflight") || request.ContainsKey("confirmation"))))
                        || !request.ContainsKey("action") || !request.ContainsKey("request_id")
                        || !request.ContainsKey("expected_owner_id") || !request.ContainsKey("token")) throw new ArgumentException();
                    if (request.ContainsKey("backend_preflight") && request["action"] != "RestartBackend") throw new ArgumentException();
                    bool offline = OfflineAction(request["action"]);
                    if (request.ContainsKey("confirmation") && request["confirmation"] != Confirmation(request["action"])) throw new ArgumentException();
                    if (offline && !request.ContainsKey("confirmation")) throw new ArgumentException();
                    if (request["action"] == "Status") return snapshot != null && (DateTime.UtcNow - published).TotalSeconds < 15
                        ? snapshot : "{\"schema\":\"omi.runtime-control.v1\",\"owner_id\":null,\"reason\":\"OWNER_NOT_ATTESTED\"}";
                    if (request["action"] == "ExecutionStatus" || request["action"] == "ExecutionStart" || request["action"] == "ExecutionStop" || request["action"] == "ExecutionPrepareUpdate") {
                        if (!ValidIdentity(pipeClient) || request["expected_owner_id"] != OwnerId)
                            return "{\"schema\":\"omi.launcher.execution.v1\",\"state\":\"UNKNOWN\",\"reason\":\"OWNER_MISMATCH\"}";
                        // Same-user local pipe authority only. Remote Backend/MCP
                        // token does not confer execution lifecycle authority.
                        var executionId = Id(request["request_id"]);
                        string reply;
                        try {
                            var action = request["action"];
                            // Lost Start replies cannot revive a later manual Stop.
                            // Owner replacement also invalidates expected_owner_id.
                            if (action == "ExecutionStart" && executionStarts.Contains(executionId)) action = "ExecutionStatus";
                            else if (action == "ExecutionStart") {
                                if (executionStarts.Count >= Capacity) throw new IOException("EXECUTION_REQUEST_CAPACITY");
                                executionStarts.Add(executionId);
                            }
                            reply = LocalExecution(action);
                        } catch (Exception error) {
                            var code = OperationDiagnostics.Safe(error.Message,
                                "EXECUTION_OWNER_UNAVAILABLE|EXECUTION_OWNER_CLOSING|EXECUTION_STOP_IN_PROGRESS|EXECUTION_OWNER_UNVERIFIED|EXECUTION_INTERPRETER_MISSING|EXECUTION_START_UNCONFIRMED|EXECUTION_REQUEST_CAPACITY",
                                "EXECUTION_OPERATION_UNCONFIRMED");
                            var unknown = code == "EXECUTION_START_UNCONFIRMED" || code == "EXECUTION_OPERATION_UNCONFIRMED";
                            reply = json.Serialize(new Dictionary<string,object> {
                                {"schema", "omi.launcher.execution.v1"}, {"state", unknown ? "UNKNOWN" : "BLOCKED"},
                                {"reason", code}, {"operation_outcome", unknown ? "UNCONFIRMED" : "NOT_STARTED"}
                            });
                        }
                        var result = json.Deserialize<Dictionary<string,object>>(reply);
                        result["owner_id"] = OwnerId; result["request_id"] = executionId;
                        result["action"] = request["action"];
                        if (!result.ContainsKey("operation_outcome")) result["operation_outcome"] = "OBSERVED";
                        return json.Serialize(result);
                    }
                    string id = Id(request["request_id"]);
                    if (request["action"] == "ReadOperation") {
                        var operation = Read(id);
                        operation.reconciliation = null;
                        if (operation.action == "SchemaUpgrade" && operation.owner_id == OwnerId &&
                            operation.state != "accepted" && operation.state != "running" && snapshot != null &&
                            (DateTime.UtcNow - published).TotalSeconds < 15) {
                            var status = json.Deserialize<Dictionary<string, object>>(snapshot);
                            if (status.ContainsKey("schema_reconciliation")) {
                                var current = json.Deserialize<OperationDiagnostics>(json.Serialize(status["schema_reconciliation"]));
                                current = OperationDiagnostics.Sanitize(current, id);
                                DateTime observed;
                                if (current != null && DateTime.TryParse(current.observed_at, out observed) &&
                                    observed.ToUniversalTime() <= DateTime.UtcNow &&
                                    (DateTime.UtcNow - observed.ToUniversalTime()).TotalSeconds < 15)
                                    operation.reconciliation = current;
                            }
                        }
                        return json.Serialize(operation);
                    }
                    if (request["action"] != "RestartBackend" && !offline) throw new ArgumentException();
                    if (!Authorized(request["token"])) return "{\"schema\":\"omi.runtime-control.v1\",\"error\":\"RUNTIME_CONTROL_FORBIDDEN\"}";
                    // Exact replay returns the durable original, including after owner replacement.
                    var existing = Read(id);
                    if (existing.reason != "NOT_FOUND") {
                        if (existing.action != request["action"]) return json.Serialize(Unknown(id, "CONTROLLER_RECOVERED_NO_REPLAY"));
                        if (request["expected_owner_id"] != existing.owner_id) return json.Serialize(Unknown(id, "OWNER_MISMATCH"));
                        return json.Serialize(existing);
                    }
                    if (request["expected_owner_id"] != OwnerId) return json.Serialize(Unknown(id, "OWNER_MISMATCH"));
                    if (!ValidIdentity(pipeClient)) return json.Serialize(new Receipt { request_id = id, action = request["action"],
                        owner_id = OwnerId, state = "blocked", reason = ownerAttested ? "BACKEND_PREFLIGHT_NOT_ATTESTED" : "OWNER_NOT_ATTESTED" });
                    var acceptedDeadline = new Omi.OwnedShutdown.LifecycleDeadline();
                    var store = StoreObservation();
                    if (store["reason"] != null) return json.Serialize(new Receipt {
                        request_id = id, action = request["action"], owner_id = OwnerId,
                        state = "unknown", reason = (string)store["reason"], next_action = (string)store["next_action"],
                        stop_outcome = "NOT_ATTEMPTED", migration_outcome = "NOT_ATTEMPTED", successor_outcome = "NOT_ATTEMPTED",
                        blockers = new[] {(string)store["reason"]}
                    }); // Not accepted or persisted: no execution authority was minted.
                    var receipt = new Receipt { request_id = id, owner_id = OwnerId, before = backend,
                        action = request["action"], actor = "authenticated_pipe_client",
                        requester = pipeClient, confirmation = Confirmation(request["action"]),
                        state = "accepted", reason = "ACCEPTED" };
                    // Bind observations to the OS pipe caller and the launcher's
                    // already-owned Backend. HTTP/model input cannot supply identity.
                    if (SameIdentity(pipeClient, backend) && request.ContainsKey("backend_preflight")) {
                        receipt.backend_preflight = ParsePreflight(request["backend_preflight"]);
                        if (receipt.backend_preflight != null) receipt.backend_preflight_identity = pipeClient;
                    }
                    if ((!offline && !ownerAttested) || snapshot == null || (DateTime.UtcNow - published).TotalSeconds >= 15) { receipt.state = "blocked"; receipt.reason = "OWNER_NOT_ATTESTED"; }
                    else if (active != null) { receipt.state = "blocked"; receipt.reason = "BUSY"; }
                    else if ((backend != null && pipeClient.pid == backend.pid && !SameIdentity(pipeClient, backend)) ||
                        (request.ContainsKey("backend_preflight") && !SameIdentity(pipeClient, backend))) {
                        receipt.state = "blocked"; receipt.reason = "BACKEND_PREFLIGHT_NOT_ATTESTED";
                    }
                    if (receipt.state == "blocked") {
                        var blockers = new List<string> { receipt.reason };
                        if (receipt.backend_preflight == null) blockers.Add("BACKEND_PREFLIGHT_NOT_ATTESTED");
                        blockers.AddRange(UnavailableRestartGates());
                        receipt.blockers = blockers.ToArray();
                    }
                    if (receipt.state == "accepted") {
                        ReleaseCaller();
                        authenticatedCaller = Process.GetProcessById(pipeClient.pid);
                        if (!SameIdentity(pipeClient, ClientIdentity(authenticatedCaller))) { ReleaseCaller(); throw new IOException(); }
                        authenticatedCallerIdentity = pipeClient; authenticatedAction = receipt.action;
                    }
                    Save(receipt); // Receipt is durable BEFORE queueing any owner action.
                    if (receipt.state == "accepted") {
                        active = id; authenticatedIntent = id; takenIntent = null;
                        operationDeadline = acceptedDeadline;
                        pending.Enqueue(id);
                    }
                    return json.Serialize(receipt);
                } catch { return "{\"schema\":\"omi.runtime-control.v1\",\"state\":\"unknown\",\"reason\":\"STORE_UNAVAILABLE\"}"; }
            }
        }
        public string TakePending() {
            lock (gate) {
                while (pending.Count != 0) {
                    var id = pending.Peek();
                    var receipt = Read(id);
                    if (receipt.state == "accepted" && receipt.owner_id == OwnerId && active == id) {
                        if (FreshAuthenticatedIntent(id) && (OfflineAction(receipt.action) || (ownerAttested && SameIdentity(receipt.before, backend)))) {
                            pending.Dequeue(); takenIntent = id; return id;
                        }
                        receipt.state = "blocked"; receipt.reason = "OWNER_NOT_ATTESTED";
                        receipt.blockers = new[] { receipt.reason };
                        Save(receipt); active = null;
                    }
                    pending.Dequeue();
                }
                return null;
            }
        }
        public string PendingAction(string id) {
            lock (gate) {
                var receipt = Read(Id(id));
                if (active != id || takenIntent != id || receipt.state != "accepted") throw new InvalidOperationException();
                return receipt.action;
            }
        }
        public bool BeginRemoteOperation(string id) {
            lock (gate) {
                var receipt = Read(Id(id));
                if (!OfflineAction(receipt.action) || active != id || takenIntent != id ||
                    receipt.state != "accepted" || receipt.owner_id != OwnerId) return false;
                bool authenticated = FreshAuthenticatedIntent(id);
                authenticatedIntent = null; takenIntent = null; ReleaseCaller();
                receipt.state = authenticated ? "running" : "blocked";
                receipt.reason = authenticated ? "RUNNING" : "OWNER_NOT_ATTESTED";
                if (authenticated) receipt.intent_consumed_at = DateTime.UtcNow.ToString("o");
                else active = null;
                try { Save(receipt); } // One durable consume before any owner lifecycle action.
                catch { active = null; throw; }
                return authenticated;
            }
        }
        public void CompleteRemoteOperation(string id, bool verified, string stop, string migration,
                string successor, Identity after, string failure) {
            CompleteRemoteOperation(id, verified, stop, migration, successor, after, failure, null);
        }
        public void CompleteRemoteOperation(string id, bool verified, string stop, string migration,
                 string successor, Identity after, string failure, string diagnosticsJson) {
            lock (gate) {
                var receipt = Read(Id(id));
                if (!OfflineAction(receipt.action) || active != id || receipt.state != "running" || receipt.owner_id != OwnerId)
                    throw new InvalidOperationException();
                // Success requires the owner's freshly published exact new generation.
                verified = verified && successor == "VERIFIED" && ownerAttested && SameIdentity(after, backend)
                    && (receipt.before == null || !SameIdentity(receipt.before, after))
                    && (DateTime.UtcNow - published).TotalSeconds < 15;
                receipt.state = verified ? "succeeded" : "unknown";
                receipt.reason = verified ? "SUCCEEDED" : "LIFECYCLE_FAILED";
                receipt.stop_outcome = stop; receipt.migration_outcome = migration;
                receipt.successor_outcome = successor; receipt.after = after;
                receipt.next_action = verified ? "Status" : "ReadOperation_then_reconcile_retained_generation";
                if (diagnosticsJson != null) {
                    try { receipt.diagnostics = OperationDiagnostics.Sanitize(json.Deserialize<OperationDiagnostics>(diagnosticsJson), receipt.request_id); }
                    catch { receipt.diagnostics = null; } // Diagnostics must never change completion/admission.
                    if (receipt.diagnostics != null) {
                        receipt.diagnostics.stop_outcome = receipt.stop_outcome;
                        receipt.diagnostics.migration_outcome = receipt.migration_outcome;
                        receipt.diagnostics.successor_outcome = receipt.successor_outcome;
                    }
                }
                // Fixed diagnostics only; never persist arbitrary exception text or paths.
                if (failure == "SCHEMA_CONFIGURED_TARGET_UNAVAILABLE") {
                    receipt.reason = failure; receipt.state = "blocked";
                    receipt.next_action = "Status_then_CheckStart_configured_target_diagnostics";
                }
                if (!verified && successor == "NOT_ATTEMPTED" && migration == "NOT_ATTEMPTED" &&
                    (stop == "NOT_ATTEMPTED" || stop == "PREVIOUSLY_STOPPED") &&
                    (failure == "SOURCE_ADOPTION_NOT_ATTESTED" || failure == "SOURCE_DIGEST_UNKNOWN" ||
                     failure == "RESTART_SOURCE_CHANGED" || failure == "RESTART_COMPATIBILITY_NOT_ATTESTED")) {
                    receipt.reason = failure;
                    receipt.state = failure == "SOURCE_DIGEST_UNKNOWN" ? "unknown" : "blocked";
                    receipt.preflight_stage = "BEFORE_START";
                    receipt.blockers = new[] {failure};
                    receipt.next_action = failure == "SOURCE_ADOPTION_NOT_ATTESTED" ? "Explicit_ApplyUpdate_required"
                        : failure == "SOURCE_DIGEST_UNKNOWN" ? "Restore_source_readability_then_Status_no_automatic_retry"
                        : "CheckStart_then_explicit_SchemaUpgrade_or_approved_release";
                }
                Save(receipt); active = null;
            }
        }
        public void BlockOwnedRestart(string id, string reason) {
            lock (gate) {
                var receipt = Read(id);
                if (receipt.state != "accepted" || receipt.owner_id != OwnerId || active != id) return;
                if (!reasons.Contains(reason)) throw new ArgumentException("FIXED_REASON_REQUIRED");
                receipt.state = "blocked"; receipt.reason = reason; receipt.blockers = new[] { reason };
                Save(receipt); active = null;
            }
        }
        bool FreshAuthenticatedIntent(string id) {
            // An accepted operation does not expire into a writer refusal. If
            // dispatch was delayed, the same elapsed deadline cuts off at once.
            var receipt = Read(id);
            return authenticatedIntent == id && operationDeadline != null &&
                authenticatedAction == receipt.action && receipt.confirmation == Confirmation(receipt.action) &&
                receipt.actor == "authenticated_pipe_client" && receipt.local_approval == null && receipt.intent_consumed_at == null &&
                SameIdentity(receipt.requester, authenticatedCallerIdentity) &&
                SameIdentity(authenticatedCallerIdentity, ClientIdentity(authenticatedCaller));
        }
        public bool BeginAuthenticatedOwnedRestart(string id, Identity current) {
            id = Id(id);
            lock (gate) {
                var receipt = Read(id);
                if (receipt.state != "accepted" || receipt.owner_id != OwnerId || active != id) return false;
                // TakePending must hand off this exact singleton. A direct caller
                // cannot consume a queued intent before the Launcher tick takes it.
                if (takenIntent != id) return false;
                bool exact = false;
                try { using (var process = Process.GetProcessById(current.pid)) exact = !process.HasExited && process.StartTime.ToUniversalTime().ToString("o") == current.created_at; }
                catch { }
                string reason = null;
                if (!FreshAuthenticatedIntent(id) || !exact || !ownerAttested ||
                    !SameIdentity(current, backend) || !SameIdentity(current, receipt.before)) reason = "OWNER_NOT_ATTESTED";
                else if (receipt.local_approval != null || (receipt.blockers != null && receipt.blockers.Length != 0))
                    reason = "CONTROLLER_RECOVERED_NO_REPLAY";
                // Consume in-memory authority BEFORE saving. An ambiguous store
                // failure can never be retried into STOP, even in this process.
                authenticatedIntent = null; takenIntent = null; ReleaseCaller();
                receipt.intent_consumed_at = DateTime.UtcNow.ToString("o");
                receipt.state = reason == null ? "running" : "blocked";
                receipt.reason = reason ?? "RUNNING";
                receipt.blockers = reason == null ? new string[0] : new[] { reason };
                Save(receipt); // durable running BEFORE existing PREPARE/STOP
                if (reason != null) active = null;
                return reason == null;
            }
        }
        public Omi.OwnedShutdown.LifecycleDeadline OwnedRestartDeadline(string id) {
            lock (gate) {
                if (active != id || operationDeadline == null) throw new InvalidOperationException("NO_ACCEPTED_DEADLINE");
                return operationDeadline;
            }
        }
        public void CompleteOwnedRestart(string id, Omi.OwnedShutdown.ProductionSession.StopEvidence stopped,
                                         Omi.OwnedShutdown.ProductionSession next, Identity verifiedIdentity,
                                         string beforeStopReason = null, bool successorAttempted = false) {
            lock (gate) {
                var receipt = Read(id);
                if (receipt.state != "running" || receipt.owner_id != OwnerId || active != id) throw new InvalidOperationException();
                receipt.state = "unknown"; receipt.reason = "LIFECYCLE_FAILED";
                receipt.stop_outcome = stopped == null ? "UNKNOWN" : stopped.State;
                receipt.migration_outcome = "NOT_ATTEMPTED";
                receipt.successor_outcome = next == null ? (successorAttempted ? "ATTEMPTED_UNCONFIRMED" : "NOT_ATTEMPTED") : "FAILED_UNCONFIRMED";
                receipt.next_action = "ReadOperation_then_reconcile_retained_generation";
                receipt.stop_evidence = stopped == null ? null : json.Deserialize<Dictionary<string,object>>(json.Serialize(stopped));
                receipt.recovery_state = stopped != null && stopped.Forced ? "RECONCILIATION_REQUIRED" : null;
                if (stopped != null && stopped.RequestId == id && stopped.BeforePid == receipt.before.pid &&
                    stopped.BeforeCreated == receipt.before.created_at && !stopped.Rearmed &&
                    ((stopped.ExactExit && stopped.State == "stopped" && stopped.Reason == "LIFESPAN_AND_EXACT_EXIT") ||
                     (stopped.ForcedExitConfirmed && stopped.State == "forced_stopped" && stopped.Reason == "HARD_CUTOFF_EXACT_OWNED_EXIT"))) {
                    if (next != null && next.Alive && next.ChildPid != receipt.before.pid && next.ChildCreated != receipt.before.created_at) {
                        receipt.after = new Identity { pid = next.ChildPid, created_at = next.ChildCreated };
                        receipt.reason = "READINESS_NOT_ATTESTED";
                        // Verification occurred before this lock; HTTP readiness
                        // queries this controller and must never run under gate.
                        if (next.StartReadinessVerified && SameIdentity(receipt.after, verifiedIdentity) &&
                            ownerAttested && SameIdentity(backend, receipt.after) &&
                            (DateTime.UtcNow - published).TotalSeconds < 15) {
                            receipt.loaded_release_identity = "APPLICATION_SOURCE_SNAPSHOT";
                            receipt.application_release_id = next.ReleaseId;
                            receipt.state = "succeeded"; receipt.reason = "SUCCEEDED";
                            receipt.successor_outcome = "VERIFIED"; receipt.next_action = "Status";
                        }
                    } else { receipt.state = "failed"; receipt.reason = "SAFE_START_UNAVAILABLE"; }
                } else if (stopped != null && stopped.RequestId == id && stopped.BeforePid == receipt.before.pid &&
                           stopped.BeforeCreated == receipt.before.created_at && stopped.Rearmed) {
                    receipt.state = "blocked"; receipt.reason = "PREFLIGHT_REARMED";
                    receipt.preflight_stage = stopped.PreflightStage;
                    receipt.rearm_evidence = "INHERITED_OWNER_ACK_SAME_LIVE_PROCESS";
                } else if (!ApplyBeforePrepareRefusal(receipt, stopped) && stopped != null &&
                           stopped.Reason == "ALL_WRITERS_DRAIN_UNAVAILABLE") receipt.reason = stopped.Reason;
                if (stopped == null && (beforeStopReason == "RESTART_SOURCE_CHANGED" ||
                    beforeStopReason == "RESTART_COMPATIBILITY_NOT_ATTESTED" ||
                    beforeStopReason == "SOURCE_ADOPTION_NOT_ATTESTED" || beforeStopReason == "SOURCE_DIGEST_UNKNOWN" ||
                    beforeStopReason == "OWNER_NOT_ATTESTED")) {
                    receipt.state = beforeStopReason == "SOURCE_DIGEST_UNKNOWN" ? "unknown" : "blocked";
                    receipt.reason = beforeStopReason;
                    receipt.stop_outcome = "NOT_ATTEMPTED"; receipt.preflight_stage = "BEFORE_STOP";
                    receipt.next_action = beforeStopReason == "SOURCE_ADOPTION_NOT_ATTESTED"
                        ? "Explicit_ApplyUpdate_required"
                        : beforeStopReason == "SOURCE_DIGEST_UNKNOWN" ? "Restore_source_readability_then_Status_no_automatic_retry"
                        : beforeStopReason == "OWNER_NOT_ATTESTED" ? "Status_then_reconcile_retained_owner"
                        : "CheckStart_then_explicit_SchemaUpgrade_or_approved_release";
                }
                receipt.blockers = receipt.state == "succeeded" ? new string[0] : new[] { receipt.reason };
                Save(receipt); active = null;
            }
        }
        internal static bool ApplyBeforePrepareRefusal(Receipt receipt, Omi.OwnedShutdown.ProductionSession.StopEvidence stopped) {
            if (receipt.before == null || stopped == null || stopped.RequestId != receipt.request_id ||
                stopped.BeforePid != receipt.before.pid || stopped.BeforeCreated != receipt.before.created_at ||
                !stopped.StopNotSent || stopped.ExactExit || stopped.Rearmed || stopped.State != "blocked" ||
                stopped.PreflightStage != "BEFORE_PREPARE" ||
                (stopped.Reason != "RESTART_SOURCE_CHANGED" && stopped.Reason != "RESTART_ABORT_PROTOCOL_UNAVAILABLE")) return false;
            receipt.state = "blocked"; receipt.reason = stopped.Reason;
            receipt.preflight_stage = stopped.PreflightStage;
            return true;
        }
        public void Start() {
            if (thread != null) throw new InvalidOperationException();
            thread = new Thread(Serve) { IsBackground = true, Name = "OMI fixed runtime pipe" };
            thread.Start();
            if (!listening.WaitOne(1500)) { Dispose(); throw new IOException("PIPE_UNAVAILABLE"); }
        }
        void Serve() {
            while (!stopping) {
                try {
                    var security = new PipeSecurity();
                    security.SetOwner(sid); security.SetAccessRuleProtection(true, false);
                    security.AddAccessRule(new PipeAccessRule(new SecurityIdentifier(WellKnownSidType.NetworkSid, null), PipeAccessRights.FullControl, AccessControlType.Deny));
                    security.AddAccessRule(new PipeAccessRule(sid, PipeAccessRights.FullControl, AccessControlType.Allow));
                    using (var server = new NamedPipeServerStream(pipeName, PipeDirection.InOut, 1, PipeTransmissionMode.Byte,
                        PipeOptions.Asynchronous, Limit, Limit, security)) {
                        pipe = server;
                        listening.Set();
                        server.WaitForConnection();
                        using (var caller = PipeClient(server)) {
                            var bytes = new List<byte>();
                            var watch = Stopwatch.StartNew();
                            while (bytes.Count < Limit && watch.ElapsedMilliseconds < 1500) {
                                var chunk = new byte[1024];
                                var read = server.BeginRead(chunk, 0, chunk.Length, null, null);
                                int count;
                                using (var wait = read.AsyncWaitHandle) {
                                    if (!wait.WaitOne(Math.Max(1, 1500 - (int)watch.ElapsedMilliseconds))) break;
                                    count = server.EndRead(read);
                                }
                                if (count == 0) break;
                                for (int i = 0; i < count; i++) bytes.Add(chunk[i]);
                                if (bytes.Count > Limit) break;
                                if (bytes[bytes.Count - 1] == 10) {
                                    var reply = Encoding.UTF8.GetBytes(Dispatch(Encoding.UTF8.GetString(bytes.ToArray()), caller) + "\n");
                                    var write = server.BeginWrite(reply, 0, reply.Length, null, null);
                                    using (var wait = write.AsyncWaitHandle) if (wait.WaitOne(500)) server.EndWrite(write);
                                    break;
                                }
                            }
                        }
                    }
                } catch { if (!stopping) Thread.Sleep(100); }
            }
        }
        public void Dispose() { stopping = true; var current = pipe; if (current != null) current.Dispose(); if (thread != null) thread.Join(2500); lock (gate) { ReleaseCaller(); } }
    }
}
