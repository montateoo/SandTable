/*
 * OctoPrint-SandTable view model.
 * Drives both the settings panel and the SandTable tab.
 */
$(function () {
    function SandtableViewModel(parameters) {
        var self = this;

        self.settings = parameters[0];
        self.loginState = parameters[1];

        self.running = ko.observable(false);
        self.phase = ko.observable("");
        self.round = ko.observable(0);
        self.rounds = ko.observable(0);
        self.currentFile = ko.observable("");
        self.nextEraser = ko.observable("");
        self.nextDraw = ko.observable("");
        self.eraserCount = ko.observable(0);
        self.drawCount = ko.observable(0);
        self.dryRun = ko.observable(true);
        self.lastError = ko.observable("");
        self.powerOff = ko.observable("");
        self.message = ko.observable("");

        // Boot safety (blackout recovery)
        self.safetyEnabled = ko.observable(false);
        self.safetyState = ko.observable("");
        self.safetyMessage = ko.observable("");
        self.safetyRegion = ko.observable("");
        self.safetyEscape = ko.observable([0, 0]);
        self.safetyLastHomed = ko.observable(null);
        self.safetyWrites = ko.observable(0);
        self.safetyWriteError = ko.observable("");
        self.safetySoftLimits = ko.observable(null);
        self.safetyHomingEnabled = ko.observable(null);
        self.safetyNotes = ko.observableArray([]);
        self.safetyTogglesSoftLimits = ko.observable(false);
        self.safetyRestorePending = ko.observableArray([]);
        self.safetyEventHoming = ko.observableArray([]);
        self.parkEnabled = ko.observable(false);
        self.parkMargin = ko.observable(0);
        self.parkLast = ko.observable(null);
        self.parkLastAt = ko.observable(null);

        self.parkText = ko.pureComputed(function () {
            if (!self.parkEnabled()) {
                return "off";
            }
            var text = "on, " + self.parkMargin() + " mm from the edges";
            if (self.parkLast()) {
                text += " — last: " + self.parkLast();
                if (self.parkLastAt()) {
                    text += " (" + new Date(self.parkLastAt() * 1000).toLocaleString() + ")";
                }
            }
            return text;
        });

        self.safetyStateText = ko.pureComputed(function () {
            var labels = {
                disabled: "Disabled (Settings → SandTable)",
                idle: "Enabled — runs at the next connect",
                pending: "Waiting for the controller",
                running: "Running",
                done: "Done",
                failed: "FAILED"
            };
            var text = labels[self.safetyState()] || self.safetyState() || "—";
            if (self.safetyMessage() && self.safetyState() !== "failed") {
                text += " — " + self.safetyMessage();
            }
            return text;
        });

        self.safetyEscapeText = ko.pureComputed(function () {
            var e = self.safetyEscape() || [0, 0];
            if (!e[0] && !e[1]) {
                return "none (already central, or position unknown) — straight to homing";
            }
            return "X " + (e[0] >= 0 ? "+" : "") + e[0] + " mm, Y " + (e[1] >= 0 ? "+" : "") + e[1] + " mm";
        });

        self.safetyLastHomedText = ko.pureComputed(function () {
            var ts = self.safetyLastHomed();
            return ts ? new Date(ts * 1000).toLocaleString() : "not since OctoPrint started";
        });

        self.stateText = ko.pureComputed(function () {
            if (!self.running()) {
                return "Idle";
            }
            var phase = self.phase() || "?";
            return "Running — " + phase + " (round " + (self.round() + 1) + "/" + self.rounds() + ")";
        });

        self.fromResponse = function (data) {
            if (!data) {
                return;
            }
            self.running(!!data.running);
            self.phase(data.phase || "");
            self.round(data.round || 0);
            self.rounds(data.rounds || 0);
            self.currentFile(data.current_file || "");
            self.nextEraser(data.next_eraser || "");
            self.nextDraw(data.next_draw || "");
            self.eraserCount(data.eraser_count || 0);
            self.drawCount(data.draw_count || 0);
            self.dryRun(!!data.dry_run);
            self.lastError(data.last_error || "");
            self.powerOff(data.poweroff_after_reboot ? "rebooted to reset the network: powering off once homed"
                                                      : (data.poweroff || ""));

            var s = data.safety || {};
            self.safetyEnabled(!!s.enabled);
            self.safetyState(s.state || "");
            self.safetyMessage(s.message || "");
            self.safetyRegion(s.region || "—");
            self.safetyEscape(s.escape || [0, 0]);
            self.safetyLastHomed(s.last_homed_at || null);
            self.safetyWrites(s.writes || 0);
            self.safetyWriteError(s.write_error || "");
            self.safetySoftLimits(s.soft_limits === undefined ? null : s.soft_limits);
            self.safetyHomingEnabled(s.homing_enabled === undefined ? null : s.homing_enabled);
            self.safetyNotes(s.notes || []);
            self.safetyTogglesSoftLimits(!!s.toggles_soft_limits);
            self.safetyRestorePending(s.restore_pending || []);
            self.safetyEventHoming(s.event_homing || []);
            self.parkEnabled(!!s.park_enabled);
            self.parkMargin(s.park_margin || 0);
            self.parkLast(s.park_last || null);
            self.parkLastAt(s.park_last_at || null);
        };

        self.refresh = function () {
            if (!self.loginState.isUser()) {
                return;
            }
            OctoPrint.simpleApiGet("sandtable").done(self.fromResponse);
        };

        self.command = function (cmd, payload) {
            return OctoPrint.simpleApiCommand("sandtable", cmd, payload || {}).done(function (resp) {
                if (resp && resp.message) {
                    self.message(resp.message);
                }
                if (resp && resp.status) {
                    self.fromResponse(resp.status);
                } else {
                    self.refresh();
                }
            });
        };

        self.start = function () { self.command("start"); };
        self.stop = function () { self.command("stop"); };
        self.skip = function () { self.command("skip"); };
        self.testOn = function () { self.command("test_plug", { state: "on" }); };
        self.testOff = function () { self.command("test_plug", { state: "off" }); };
        self.runSafety = function () {
            if (confirm("Move the carriage away from the nearest edges and run homing now?")) {
                self.command("safety_run");
            }
        };
        self.parkNow = function () {
            if (confirm("Move the carriage away from any edge closer than the park margin now?")) {
                self.command("park_now");
            }
        };
        self.simulate = function () {
            if (confirm("Run the power-off sequence now? (Dry-run is honored.)")) {
                self.command("simulate_complete");
            }
        };

        self.onStartupComplete = function () { self.refresh(); };
        self.onAfterTabChange = function (current) {
            if (current === "#tab_plugin_sandtable") {
                self.refresh();
            }
        };
        self.onDataUpdaterPluginMessage = function (plugin) {
            if (plugin === "sandtable") {
                self.refresh();
            }
        };
    }

    OCTOPRINT_VIEWMODELS.push({
        construct: SandtableViewModel,
        dependencies: ["settingsViewModel", "loginStateViewModel"],
        elements: ["#tab_plugin_sandtable"]
    });
});
