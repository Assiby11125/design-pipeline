import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import http from "node:http";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";

// Chromium joins the job before it can launch any children. The supervisor
// stays alive until the job is empty, including when Chromium exits first.
const windowsBrowserSupervisor = String.raw`
import os
import subprocess
import sys
import threading

sys.path.insert(0, sys.argv[1])
from codex_bridge_mcp import WindowsJob

stop = threading.Event()

def watch_for_shutdown():
    try:
        os.read(sys.stdin.fileno(), 1)
    finally:
        stop.set()

threading.Thread(target=watch_for_shutdown, daemon=True).start()
with WindowsJob() as job:
    with subprocess.Popen(sys.argv[2:], stdin=subprocess.DEVNULL, creationflags=job.CREATE_SUSPENDED) as browser:
        try:
            job.attach_and_resume(browser.pid)
        except OSError:
            browser.kill()
            raise
        try:
            while browser.poll() is None and not stop.wait(0.05):
                continue
        finally:
            job.terminate()
            job.wait_until_empty(5)
`;

const stage = (executor, model, timeout_sec) => ({
    executor, model, timeout_sec, reasoning_effort: "high", enable_web_search: false,
});
const initialRouting = {
    version: 1,
    stages: {
        plan: stage("agy", "ag/gpt-6.2-sol", 600),
        implement: stage("codex", "ag/gpt-6.2-sol", 900),
        review: stage("codex", "ag/gpt-6.2-astra", 600),
    },
    custom_models: [],
    codex_runtime: "auto",
    codex_custom_path: "",
    sync_codex_config: false,
    implement_model_tier: "auto",
};

async function mountPanel(routing, detected, omp) {
    const frame = document.querySelector("#panel");
    const host = window.routingPanelHost = {
        initializeCalls: 0, initialized: 0, saveCalls: [], deferSave: false, pendingSave: null, failNextRender: false,
        omp,
    };
    window.addEventListener("message", ({ source, data }) => {
        if (source !== frame.contentWindow || data?.jsonrpc !== "2.0") return;
        const reply = (fields) => source.postMessage({ jsonrpc: "2.0", id: data.id, ...fields }, "*");
        if (data.method === "ui/initialize") {
            host.initializeCalls++;
            reply({
                result: {
                    protocolVersion: data.params.protocolVersion,
                    hostInfo: { name: "routing-panel-test", version: "1.0.0" },
                    hostCapabilities: { serverTools: {} },
                    hostContext: { theme: "light" },
                },
            });
        } else if (data.method === "ui/notifications/initialized") {
            host.initialized++;
        } else if (data.method === "tools/call") {
            const { name, arguments: args } = data.params;
            if (name === "codex_save_routing") {
                host.saveCalls.push(args);
                routing = { ...routing, ...args };
            } else if (name !== "codex_get_routing") {
                reply({ error: { code: -32601, message: `Unexpected tool ${name}` } });
                return;
            }
            const runtime = routing.codex_runtime;
            const custom = routing.codex_custom_path || null;
            const codex_runtimes = {
                ...detected,
                custom,
                active: runtime === "auto" ? detected.active : runtime === "custom" ? custom : detected[runtime],
            };
            const structuredContent = {
                routing,
                local_models: ["ag/gpt-6.2-sol", "ag/gpt-6.2-astra"],
                codex_runtimes,
                omp_models: omp.models,
                omp_runtime: routing.omp_custom_path
                    ? { available: true, path: routing.omp_custom_path, version: omp.version, source: "custom" }
                    : { available: false, path: null, version: null, source: null },
                synced_codex_config: routing.sync_codex_config,
                config_path: host.failNextRender ? { routingPanelTestError: true } : "routing.json",
                warnings: [],
            };
            host.failNextRender = false;
            const respond = () => reply({
                result: {
                    content: [{ type: "text", text: JSON.stringify(structuredContent) }],
                    structuredContent,
                    isError: false,
                },
            });
            if (name === "codex_save_routing" && host.deferSave) host.pendingSave = respond;
            else respond();
        }
    });
    const response = await fetch("/routing_panel.html");
    if (!response.ok) throw new Error(`Panel request failed (${response.status})`);
    frame.srcdoc = await response.text();
}

function findBrowser() {
    const locations = [
        process.env["ProgramFiles(x86)"], process.env.ProgramW6432, process.env.ProgramFiles, process.env.LOCALAPPDATA,
    ].filter(Boolean);
    const standardPaths = ["Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"]
        .flatMap((suffix) => locations.map((directory) => path.join(directory, suffix)));
    const binary = [process.env.CHROME_BIN, ...standardPaths]
        .find((candidate) => candidate && fs.statSync(candidate, { throwIfNoEntry: false })?.isFile());
    if (!binary) throw new Error("Could not find Edge or Chrome. Set CHROME_BIN to the browser executable.");
    return binary;
}

function check(condition, message) {
    if (!condition) throw new Error(message);
}

async function waitFor(label, predicate, timeout = 10_000, lastError = () => undefined) {
    const deadline = Date.now() + timeout;
    do {
        const result = await predicate();
        if (result) return result;
        await new Promise((resolve) => setTimeout(resolve, 50));
    } while (Date.now() < deadline);
    const cause = lastError();
    const details = cause ? `\nLast read error: ${cause.message}` : "";
    throw new Error(`Timed out waiting for ${label}${details}`, { cause });
}

function signalProcessGroup(pid, signal) {
    try {
        return process.kill(-pid, signal);
    } catch (error) {
        if (error.code !== "ESRCH") throw error;
        return false;
    }
}

async function connectDebugger(url, errors) {
    const socket = new WebSocket(url);
    const pending = new Map();
    let nextId = 0;
    socket.addEventListener("message", ({ data }) => {
        const { id, method, params, result, error } = JSON.parse(data);
        const request = pending.get(id);
        if (request) {
            pending.delete(id);
            clearTimeout(request.timer);
            if (error) request.reject(new Error(error.message));
            else request.resolve(result);
        } else if (method === "Runtime.exceptionThrown") {
            const details = params.exceptionDetails;
            errors.push(`Runtime.exceptionThrown: ${details.exception?.description || details.text}`);
        } else if (method === "Runtime.consoleAPICalled" && ["error", "assert"].includes(params.type)) {
            errors.push(`Console ${params.type}: ${params.args.map((arg) => arg.description ?? arg.value).join(" ")}`);
        } else if (method === "Log.entryAdded" && params.entry.level === "error") {
            errors.push(`${params.entry.source}: ${params.entry.text}`);
        }
    });
    socket.addEventListener("close", () => {
        for (const { timer, reject } of pending.values()) {
            clearTimeout(timer);
            reject(new Error("DevTools WebSocket closed"));
        }
        pending.clear();
    });
    try {
        await waitFor("DevTools WebSocket", () => {
            check(socket.readyState !== WebSocket.CLOSED, "DevTools WebSocket could not connect");
            return socket.readyState === WebSocket.OPEN;
        });
    } catch (error) {
        socket.close();
        throw error;
    }

    async function send(method, params = {}, timeout = 5_000) {
        check(socket.readyState === WebSocket.OPEN, "DevTools WebSocket is not connected");
        return new Promise((resolve, reject) => {
            const id = ++nextId;
            const timer = setTimeout(() => {
                pending.delete(id);
                reject(new Error(`DevTools command timed out: ${method}`));
            }, timeout);
            pending.set(id, { timer, resolve, reject });
            socket.send(JSON.stringify({ id, method, params }));
        });
    }
    return {
        send,
        close: () => socket.close(),
        async evaluate(fn, argument) {
            const { result, exceptionDetails } = await send("Runtime.evaluate", {
                expression: `(${fn})(${JSON.stringify(argument) ?? ""})`,
                awaitPromise: true,
                returnByValue: true,
            });
            if (exceptionDetails) throw new Error(exceptionDetails.exception?.description || exceptionDetails.text);
            return result.value;
        },
    };
}

function panelState() {
    const root = document.querySelector("#panel")?.contentDocument?.querySelector("#root");
    const card = root?.querySelector(".runtime-card");
    const select = card?.querySelector("select");
    const customPath = card?.querySelector(".runtime-row input");
    const sync = card?.querySelector("input[type=checkbox]");
    const refreshButton = root?.querySelector("#refresh-models");
    const handoffModel = root?.querySelector("#handoff-model");
    const implementStage = root?.querySelector('[aria-labelledby="implement-title"]');
    const tierGroup = implementStage?.querySelector('[role=group][aria-label="写码模型强弱档位"]');
    return {
        title: root?.querySelector("h1")?.textContent,
        stages: Array.from(root?.querySelectorAll(".stage-grid h2") ?? [], (heading) => heading.textContent),
        rootChildren: root?.childElementCount ?? 0,
        runtime: select?.value,
        runtimeOptions: Object.fromEntries(Array.from(select?.options ?? [], (option) => [option.value, option.text])),
        probe: card?.querySelector(".catalog-status")?.textContent ?? "",
        customPath: customPath?.value,
        sync: sync?.checked,
        runtimeDisabled: select?.matches(":disabled"),
        customPathDisabled: customPath?.matches(":disabled"),
        syncDisabled: sync?.matches(":disabled"),
        ompProbe: root?.querySelector("#omp-probe")?.textContent ?? "",
        ompPath: root?.querySelector("#omp-custom-path")?.value,
        handoff: {
            enabled: root?.querySelector("#handoff-enabled")?.checked,
            threshold_percent: root?.querySelector("#handoff-threshold")?.valueAsNumber,
            model: handoffModel?.value,
            thinking: root?.querySelector("#handoff-thinking")?.value,
            timeout_sec: root?.querySelector("#handoff-timeout")?.valueAsNumber,
        },
        handoffModelOptions: Array.from(handoffModel?.options ?? [], (option) => ({
            value: option.value, label: option.textContent,
        })),
        handoffManualModel: root?.querySelector("#handoff-manual-model")?.value ?? "",
        refresh: {
            exists: Boolean(refreshButton),
            className: refreshButton?.className ?? "",
            ariaLabel: refreshButton?.getAttribute("aria-label") ?? "",
            title: refreshButton?.getAttribute("title") ?? "",
            paths: refreshButton?.querySelectorAll("svg path").length ?? 0,
            text: refreshButton?.textContent ?? "",
        },
        tier: {
            pressed: tierGroup?.querySelector("button[aria-pressed=true]")?.textContent ?? "",
            alert: implementStage?.querySelector(".tier-alert")?.textContent ?? "",
            note: implementStage?.querySelector(".agy-note")?.textContent ?? "",
            buttons: Array.from(tierGroup?.querySelectorAll("button") ?? [], (button) => button.textContent),
        },
        executors: Array.from(
            root?.querySelectorAll('.stage-grid .executor[aria-label$="的执行方"] .segment[aria-pressed=true]') ?? [],
            (button) => button.textContent,
        ),
        status: root?.querySelector("[role=status]")?.textContent ?? "",
        alert: root?.querySelector("[role=alert]")?.textContent ?? "",
        reloadLabel: root?.querySelector("button.utility")?.textContent,
        saveEnabled: root?.querySelector("button.save")?.disabled === false,
        initializeCalls: window.routingPanelHost?.initializeCalls,
        initialized: window.routingPanelHost?.initialized,
        saveCalls: window.routingPanelHost?.saveCalls ?? [],
        pendingSave: Boolean(window.routingPanelHost?.pendingSave),
    };
}

async function exercisePanel(cdp, errors, runtimes, customPath, omp) {
    async function expectPanel(label, matches) {
        const state = await waitFor(label, async () => {
            const view = await cdp.evaluate(panelState);
            check(errors.length === 0, `${label}\n${errors.join("\n")}`);
            return matches(view) && view;
        });
        check(state.rootChildren > 0 && state.title === "三省台" && state.runtime, `${label}: panel content disappeared`);
        return state;
    }

    async function selectRuntime(runtime, ...details) {
        await cdp.evaluate((value) => {
            const doc = document.querySelector("#panel").contentDocument;
            const select = doc.querySelector(".runtime-card select");
            select.value = value;
            select.dispatchEvent(new doc.defaultView.Event("change", { bubbles: true }));
        }, runtime);
        await expectPanel(`runtime ${runtime}`, (view) =>
            view.runtime === runtime && details.every((detail) => view.probe.includes(detail)));
    }

    const initial = await expectPanel("initial configuration", (view) =>
        view.initializeCalls === 1 && view.initialized === 1 && view.saveEnabled && view.runtime === "auto");
    check(
        JSON.stringify(initial.stages) === JSON.stringify([
            "中书省（规划与方案）", "尚书省（写代码与测试）", "门下省（冷启动审验与封驳）",
        ]),
        `Unexpected stage headings: ${initial.stages.join(", ")}`,
    );
    const options = initial.runtimeOptions;
    check(options.auto === "自动探测（推荐）" && options.custom === "自定义路径", "Unexpected auto/custom options");
    check(options.desktop?.endsWith("(已就绪)") && options.appserver?.endsWith("(已就绪)"), "Missing ready labels");
    check(options.cli?.endsWith("(未安装)"), "Missing uninstalled label");
    check(initial.ompPath === "" && initial.ompProbe.includes("未检测到可用的 OMP 执行端"), "Missing OMP probe status");
    const defaultHandoff = { enabled: true, threshold_percent: 3, model: "", thinking: "high", timeout_sec: 1800 };
    assert.deepEqual(initial.handoff, defaultHandoff);

    const handoffSelect = await cdp.evaluate(() => {
        const select = document.querySelector("#panel").contentDocument.querySelector("#handoff-model");
        return {
            tag: select?.tagName,
            firstValue: select?.options[0]?.value,
            firstLabel: select?.options[0]?.textContent,
            values: Array.from(select?.options ?? [], (option) => option.value),
        };
    });
    check(handoffSelect.tag === "SELECT" && handoffSelect.firstValue === ""
        && handoffSelect.firstLabel === "留空（自动继承 OMP 写码模型或 OMP 默认）",
        `Unexpected handoff model selector: ${JSON.stringify(handoffSelect)}`);
    check(omp.models.every((model) => handoffSelect.values.includes(model)),
        `Handoff model selector missing OMP models: ${handoffSelect.values.join(", ")}`);
    check(initial.refresh.exists && initial.refresh.className.includes("utility")
        && initial.refresh.className.includes("icon-refresh")
        && initial.refresh.ariaLabel === "刷新清单"
        && initial.refresh.title === "刷新 Magpie / OMP 模型清单"
        && initial.refresh.paths === 2 && initial.refresh.text === "",
        `Unexpected refresh icon button: ${JSON.stringify(initial.refresh)}`);
    check(initial.tier.pressed === "自动识别" && initial.tier.buttons.length === 3
        && initial.tier.note.includes("当前按【强模型】处理，使用标准工程任务书"),
        `Unexpected initial model tier UI: ${JSON.stringify(initial.tier)}`);

    await editField("#handoff-threshold", "9");
    await expectPanel("dirty handoff draft before refresh", (view) => view.handoff.threshold_percent === 9);
    await cdp.evaluate(() => {
        document.querySelector("#panel").contentDocument.querySelector("#refresh-models").click();
    });
    const refreshed = await expectPanel("refresh keeps unsaved draft", (view) =>
        view.status.includes("本机模型清单已刷新（Codex 2 / OMP 3）")
        && view.status.includes("有未保存改动") && view.handoff.threshold_percent === 9);
    check(refreshed.refresh.paths === 2, "Refresh icon changed after refresh");
    await editField("#handoff-threshold", "3");
    await expectPanel("handoff draft restored", (view) => view.handoff.threshold_percent === 3);

    await selectRuntime("desktop", "已就绪", runtimes.desktop);
    await selectRuntime("appserver", "已就绪", runtimes.appserver);
    await selectRuntime("cli", "未安装");
    await selectRuntime("custom", "自定义路径", "未填写路径");
    await cdp.evaluate(() => {
        document.querySelector("#panel").contentDocument.querySelector(".runtime-card .runtime-row input").focus();
    });
    await cdp.send("Input.insertText", { text: customPath });
    await expectPanel("custom path input", (view) =>
        view.customPath === customPath && view.probe.includes(customPath) && view.probe.includes("保存时校验"));
    await selectRuntime("auto", "自动探测", runtimes.active);

    for (const checked of [true, false]) {
        await cdp.evaluate(() => {
            document.querySelector("#panel").contentDocument.querySelector(".runtime-card input[type=checkbox]").click();
        });
        await expectPanel(`sync checkbox ${checked}`, (view) => view.sync === checked);
    }

    const clickSave = () => cdp.evaluate(() => {
        document.querySelector("#panel").contentDocument.querySelector("button.save").click();
    });
    await selectRuntime("cli", "未安装");
    await clickSave();
    const blocked = await expectPanel("unavailable-runtime save error", (view) =>
        view.status.includes("所选的 Codex 执行端当前未安装或未检测到"));
    check(blocked.saveCalls.length === 0, "The unavailable CLI triggered a save request");

    await selectRuntime("desktop", "已就绪", runtimes.desktop);
    await clickSave();
    const saved = await expectPanel("successful desktop save", (view) => view.status.includes("已保存"));
    check(saved.saveCalls.length === 1, `Unexpected number of save requests: ${saved.saveCalls.length}`);
    const [args] = saved.saveCalls;
    check(args.codex_runtime === "desktop", "The save request did not select desktop");
    check(args.codex_custom_path === customPath, "The custom path was lost when switching runtimes");
    check(args.sync_codex_config === false, "The save request did not preserve the unchecked sync setting");
    check(args.implement_model_tier === "auto", "The save request did not include the default model tier");
    assert.equal(args.omp_custom_path, "");
    assert.deepEqual(args.handoff, defaultHandoff);

    await selectRuntime("custom", customPath);
    await cdp.evaluate(() => {
        const doc = document.querySelector("#panel").contentDocument;
        doc.querySelector(".runtime-card input[type=checkbox]").click();
        window.routingPanelHost.deferSave = true;
    });
    await expectPanel("custom settings before save", (view) =>
        view.sync && !view.runtimeDisabled && !view.customPathDisabled && !view.syncDisabled);
    await clickSave();
    const saving = await expectPanel("pending custom settings save", (view) =>
        view.pendingSave && view.status.includes("正在保存配置"));
    check(saving.runtimeDisabled && saving.customPathDisabled && saving.syncDisabled && !saving.saveEnabled,
        "All runtime fields and the save button must be disabled while waiting for the save response");
    await cdp.evaluate(() => {
        const host = window.routingPanelHost;
        host.pendingSave();
        host.pendingSave = null;
        host.deferSave = false;
    });
    const savedCustom = await expectPanel("runtime fields reenabled after save", (view) =>
        view.status.includes("已保存") && view.saveEnabled
        && !view.runtimeDisabled && !view.customPathDisabled && !view.syncDisabled);
    check(savedCustom.saveCalls.length === 2 && savedCustom.runtime === "custom"
        && savedCustom.customPath === customPath && savedCustom.sync, "The custom settings changed after save");

    await cdp.evaluate(() => {
        // The panel renders config_path as a React child. An object triggers a render error.
        window.routingPanelHost.failNextRender = true;
        document.querySelector("#panel").contentDocument.querySelector(".heading button.utility").click();
    });
    await waitFor("Chinese React render fallback", async () => {
        const view = await cdp.evaluate(panelState);
        return view.alert === "面板渲染时发生错误，请重新载入面板。" && view.reloadLabel === "重新载入面板";
    });
    const renderErrors = errors.splice(0);
    check(renderErrors.length > 0 && renderErrors.every((error) => error.includes("routingPanelTestError")),
        `Unexpected diagnostics from render fault:\n${renderErrors.join("\n")}`);
    await cdp.evaluate(() => {
        document.querySelector("#panel").contentDocument.querySelector("#root button.utility").click();
    });
    const recovered = await expectPanel("form restored after second handshake", (view) =>
        view.initializeCalls === 2 && view.initialized === 2 && view.saveEnabled
        && view.runtime === "custom" && view.customPath === customPath && view.sync);
    check(!recovered.alert && JSON.stringify(recovered.stages) === JSON.stringify(initial.stages)
        && recovered.saveCalls.length === 2, "Reload did not restore the saved form");

    await selectRuntime("cli", "未安装");
    await cdp.evaluate(() => {
        const doc = document.querySelector("#panel").contentDocument;
        for (const group of doc.querySelectorAll('.stage-grid .executor[aria-label$="的执行方"]')) {
            Array.from(group.querySelectorAll("button")).find((button) => button.textContent === "交给 OMP").click();
        }
    });
    await expectPanel("OMP selected in all stages", (view) =>
        view.executors.length === 3 && view.executors.every((name) => name === "交给 OMP"));

    const originalOmpModels = [...omp.models];
    await cdp.evaluate(() => {
        window.routingPanelHost.omp.models = [];
        document.querySelector("#panel").contentDocument.querySelector("#refresh-models").click();
    });
    await expectPanel("OMP models fall back to local models", (view) =>
        view.status.includes("本机模型清单已刷新（Codex 2 / OMP 0）"));
    const fallbackOptions = await cdp.evaluate(() => Array.from(
        document.querySelector("#panel").contentDocument.querySelector("#plan-model").options,
        (option) => option.value,
    ));
    assert.deepEqual(fallbackOptions, ["ag/gpt-6.2-sol", "ag/gpt-6.2-astra"]);
    const fallbackHandoffOptions = await cdp.evaluate(() => Array.from(
        document.querySelector("#panel").contentDocument.querySelector("#handoff-model").options,
        (option) => option.value,
    ));
    check(fallbackHandoffOptions.includes("ag/gpt-6.2-sol") && fallbackHandoffOptions.includes("ag/gpt-6.2-astra"),
        "Handoff dropdown did not fall back to local models");
    await cdp.evaluate((models) => {
        window.routingPanelHost.omp.models = models;
        document.querySelector("#panel").contentDocument.querySelector("#refresh-models").click();
    }, originalOmpModels);
    await expectPanel("OMP models restored", (view) =>
        view.status.includes("本机模型清单已刷新（Codex 2 / OMP 3）"));

    const readModelOptions = () => cdp.evaluate(() => {
        const doc = document.querySelector("#panel").contentDocument;
        return Array.from(doc.querySelector("#plan-model").options, (option) => option.value);
    });
    assert.deepEqual(await readModelOptions(), [...new Set([...omp.models, initialRouting.stages.plan.model])]);

    async function editField(selector, value) {
        await cdp.evaluate(({ selector, value }) => {
            const doc = document.querySelector("#panel").contentDocument;
            const input = doc.querySelector(selector);
            if (input.type === "checkbox") {
                if (input.checked !== value) input.click();
                return;
            }
            if (input.tagName === "SELECT") {
                input.value = value;
                input.dispatchEvent(new doc.defaultView.Event("change", { bubbles: true }));
                return;
            }
            const { set } = Object.getOwnPropertyDescriptor(doc.defaultView.HTMLInputElement.prototype, "value");
            set.call(input, value);
            input.dispatchEvent(new doc.defaultView.Event("input", { bubbles: true }));
        }, { selector, value });
    }

    const planModel = omp.models[0];
    const reviewModel = omp.models[1];
    const manualModel = "local/omp-handwritten";
    const weakModel = "workbuddy/deepseek-v4.1-flash";
    const handoffManualModel = "local/omp-resume";
    await editField("#plan-model", planModel);
    await editField("#review-model", reviewModel);
    await editField('[aria-labelledby="implement-title"] .manual-model input', ` ${manualModel} `);
    await cdp.evaluate(() => {
        const stage = document.querySelector("#panel").contentDocument.querySelector('[aria-labelledby="implement-title"]');
        stage.querySelector(".manual-model button").click();
        stage.querySelector("summary").click();
    });
    assert.deepEqual(await readModelOptions(),
        [...new Set([...omp.models, manualModel])], "Manual models should be shared with the OMP model menu");

    await editField('[aria-labelledby="implement-title"] .manual-model input', weakModel);
    await cdp.evaluate(() => {
        const stage = document.querySelector("#panel").contentDocument.querySelector('[aria-labelledby="implement-title"]');
        stage.querySelector(".manual-model button").click();
    });
    const autoWeak = await expectPanel("DeepSeek model auto weak tier", (view) =>
        view.tier.pressed === "自动识别" && view.tier.alert.includes(`检测到「${weakModel}」`)
        && view.tier.alert.includes("已自动启用【弱模型模式】"));
    check(autoWeak.tier.note === "", "Weak tier should not show the strong-model note");

    await cdp.evaluate(() => {
        const doc = document.querySelector("#panel").contentDocument;
        Array.from(doc.querySelectorAll('[aria-label="写码模型强弱档位"] button'))
            .find((button) => button.textContent === "强模型（标准任务书）").click();
    });
    const manualStrong = await expectPanel("manual strong tier", (view) =>
        view.tier.pressed === "强模型（标准任务书）" && view.tier.alert === ""
        && view.tier.note.includes("当前按【强模型】处理，使用标准工程任务书"));
    check(manualStrong.tier.buttons.length === 3, "Expected three model tier buttons");

    await cdp.evaluate(() => {
        const doc = document.querySelector("#panel").contentDocument;
        Array.from(doc.querySelectorAll('[aria-label="写码模型强弱档位"] button'))
            .find((button) => button.textContent === "弱模型（超详尽任务书）").click();
    });
    const manualWeak = await expectPanel("manual weak tier", (view) =>
        view.tier.pressed === "弱模型（超详尽任务书）" && view.tier.alert.includes("已手动确认为【弱模型/执行器】"));
    check(manualWeak.tier.note === "", "Manual weak tier should not show the strong-model note");

    await editField("#implement-effort", "max");
    await editField("#implement-timeout", "725");
    await editField("#implement-web-search", true);
    await editField("#omp-custom-path", ` ${omp.customPath} `);
    await editField("#handoff-enabled", false);
    await editField("#handoff-threshold", "51");
    await clickSave();
    const invalidHandoff = await expectPanel("out-of-range handoff threshold", (view) =>
        view.status.includes("阈值须为 1–50 内的整数"));
    assert.equal(invalidHandoff.saveCalls.length, 2);

    await editField("#handoff-model", reviewModel);
    await expectPanel("handoff model dropdown selection", (view) => view.handoff.model === reviewModel);
    await editField("#handoff-manual-model", ` ${handoffManualModel} `);
    await cdp.evaluate(() => {
        const doc = document.querySelector("#panel").contentDocument;
        doc.querySelector("#handoff-manual-model").closest(".manual-model").querySelector("button").click();
    });
    const handoffManualState = await expectPanel("handoff manual model selection", (view) =>
        view.handoff.model === handoffManualModel && view.handoffManualModel === "");
    check(handoffManualState.handoffModelOptions.some((option) =>
        option.value === handoffManualModel && option.label === handoffManualModel),
        "Handoff manual model was not added to the dropdown");

    const handoff = {
        enabled: false, threshold_percent: 12, model: handoffManualModel, thinking: "medium", timeout_sec: 1400,
    };
    await editField("#handoff-threshold", String(handoff.threshold_percent));
    await editField("#handoff-thinking", handoff.thinking);
    await editField("#handoff-timeout", String(handoff.timeout_sec));
    await clickSave();
    const savedOmp = await expectPanel("successful OMP save", (view) =>
        view.saveCalls.length === 3 && view.status.includes("已保存"));
    assert.deepEqual(savedOmp.saveCalls[2], {
        stages: {
            plan: stage("omp", planModel, 600),
            implement: {
                ...stage("omp", weakModel, 725), reasoning_effort: "max", enable_web_search: true,
            },
            review: stage("omp", reviewModel, 600),
        },
        custom_models: [manualModel, weakModel, handoffManualModel],
        codex_runtime: "cli",
        codex_custom_path: customPath,
        sync_codex_config: true,
        omp_custom_path: omp.customPath,
        implement_model_tier: "weak",
        handoff,
    });
    assert.deepEqual(savedOmp.handoff, handoff);
    assert.equal(savedOmp.ompPath, omp.customPath);
    check(savedOmp.ompProbe.includes("已就绪") && savedOmp.ompProbe.includes(omp.customPath)
        && savedOmp.ompProbe.includes(omp.version), `Unexpected OMP probe: ${savedOmp.ompProbe}`);

    await cdp.evaluate(() => {
        const doc = document.querySelector("#panel").contentDocument;
        Array.from(doc.querySelectorAll('[aria-label="写码模型强弱档位"] button'))
            .find((button) => button.textContent === "强模型（标准任务书）").click();
    });
    await expectPanel("strong tier selected after save", (view) =>
        view.tier.pressed === "强模型（标准任务书）" && view.tier.alert === "");
    await clickSave();
    const savedStrong = await expectPanel("strong tier saved", (view) =>
        view.saveCalls.length === 4 && view.status.includes("已保存"));
    assert.equal(savedStrong.saveCalls[3].implement_model_tier, "strong");
}

const panelHtml = fs.readFileSync(new URL("../ui/routing_panel.html", import.meta.url));
const binary = findBrowser();
const tempParent = fs.realpathSync(os.tmpdir());
const tempRoot = fs.mkdtempSync(path.join(tempParent, "codex-routing-ui-"));
const errors = [];
const windows = process.platform === "win32";
let server;
let browser;
let cdp;
let failure;
let browserStderr = "";
const browserRunning = () => browser?.pid && browser.exitCode === null && browser.signalCode === null;
try {
    const profile = path.join(tempRoot, "profile");
    const browserTemp = path.join(tempRoot, "temp");
    const desktopPath = path.join(tempRoot, "WindowsApps", "OpenAI.Codex", "app", "resources", "codex.exe");
    const runtimes = {
        desktop: desktopPath,
        appserver: path.join(tempRoot, ".codex", "plugins", ".plugin-appserver", "codex.exe"),
        cli: null,
        custom: null,
        active: desktopPath,
    };
    const customPath = path.join(tempRoot, "custom tools", "codex.exe");
    const omp = {
        models: ["local/omp-fast", "local/omp-review", "local/omp-fast"],
        version: "omp v19.4.11",
        customPath: path.join(tempRoot, "自定义工具", "omp.exe"),
    };
    const hostHtml = `<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<link rel="icon" href="data:,"><title>三省台测试宿主</title>
<iframe id="panel" title="三省台" width="1024" height="768"></iframe>
<script>(${mountPanel})(${JSON.stringify(initialRouting)},${JSON.stringify(runtimes)},${JSON.stringify(omp)})</script></html>`;
    server = http.createServer((request, response) => {
        if (request.url === "/") {
            response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" }).end(hostHtml);
        } else if (request.url === "/routing_panel.html") {
            response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" }).end(panelHtml);
        } else {
            response.writeHead(404).end();
        }
    });

    fs.mkdirSync(browserTemp);
    await new Promise((resolve, reject) => {
        server.once("error", reject);
        server.listen(0, "127.0.0.1", resolve);
    });
    const browserArgs = [
        "--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`,
        "--no-first-run", "--disable-gpu", "--disable-background-networking", "--disable-component-update",
        "--disable-sync", "--no-default-browser-check", "--metrics-recording-only", "about:blank",
    ];
    const supervisorArgs = ["-B", "-c", windowsBrowserSupervisor, fileURLToPath(new URL("../", import.meta.url))];
    browser = spawn(windows ? "python" : binary, windows ? [...supervisorArgs, binary, ...browserArgs] : browserArgs, {
        env: { ...process.env, TEMP: browserTemp, TMP: browserTemp, TMPDIR: browserTemp },
        stdio: [windows ? "pipe" : "ignore", "ignore", "pipe"], detached: !windows, windowsHide: true,
    });
    browser.stderr?.on("data", (chunk) => { browserStderr = (browserStderr + chunk).slice(-3000); });
    await new Promise((resolve, reject) => {
        browser.once("spawn", resolve);
        browser.once("error", reject);
    });

    const portFile = path.join(profile, "DevToolsActivePort");
    let lastPortReadError;
    const port = await waitFor("browser DevTools port", () => {
        check(browserRunning(), `Browser exited during startup\n${browserStderr}`);
        try {
            const match = fs.readFileSync(portFile, "utf8").match(/^(\d+)\r?\n/);
            const number = Number(match?.[1]);
            return number > 0 && number <= 65535 && number;
        } catch (error) {
            if (!["EBUSY", "EACCES", "ENOENT"].includes(error.code)) throw error;
            lastPortReadError = error;
            return false;
        }
    }, 10_000, () => lastPortReadError);
    const target = await waitFor("browser page target", async () => {
        const response = await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(1_000) })
            .catch(() => null);
        if (!response?.ok) return false;
        return (await response.json()).find((page) => page.type === "page" && page.webSocketDebuggerUrl);
    });
    cdp = await connectDebugger(target.webSocketDebuggerUrl, errors);
    await Promise.all([cdp.send("Runtime.enable"), cdp.send("Log.enable")]);
    const navigation = await cdp.send("Page.navigate", { url: `http://127.0.0.1:${server.address().port}/` });
    check(!navigation.errorText, `Host page navigation failed: ${navigation.errorText}`);
    await exercisePanel(cdp, errors, runtimes, customPath, omp);
} catch (error) {
    failure = error;
} finally {
    try {
        try {
            if (browserRunning() && cdp) {
                const closeError = await cdp.send("Browser.close", {}, 1_000).then(() => null, (error) => error);
                try {
                    await waitFor("graceful browser exit", () => !browserRunning(), 5_000);
                } catch (error) {
                    console.warn(`Graceful browser shutdown failed: ${(closeError || error).message}`);
                }
            }
            if (browser?.pid) {
                if (windows) {
                    if (browserRunning()) browser.stdin.end();
                    await waitFor("browser job exit", () => !browserRunning());
                    check(browser.exitCode === 0, `Browser job supervisor failed to confirm cleanup\n${browserStderr}`);
                } else {
                    signalProcessGroup(browser.pid, "SIGKILL");
                    await waitFor("browser process group exit", () => !signalProcessGroup(browser.pid, 0), 5_000);
                }
            }
        } finally {
            cdp?.close();
            if (server) await new Promise((resolve) => server.close(resolve));
        }
    } catch (error) {
        if (failure) console.error(error.message);
        else failure = error;
    } finally {
        try {
            const resolvedRoot = fs.realpathSync(tempRoot);
            check(resolvedRoot === tempRoot && path.dirname(resolvedRoot) === tempParent,
                `Unexpected browser temp root ${resolvedRoot}`);
            fs.rmSync(resolvedRoot, { recursive: true, force: true, maxRetries: 20, retryDelay: 100 });
            check(fs.lstatSync(tempRoot, { throwIfNoEntry: false }) === undefined, "Temp root still exists");
        } catch (error) {
            const cleanupError = new Error(`Browser temp cleanup failed for ${tempRoot}: ${error.message}`, { cause: error });
            if (failure) console.error(cleanupError);
            else failure = cleanupError;
        }
    }
}
if (failure) throw failure;
console.log(`PASS routing panel UI (${path.basename(binary)})`);
