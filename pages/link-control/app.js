// AstrBot Link 控制页脚本，管理插件设置并展示两端连接状态

const bridge = window.AstrBotPluginPage;
const $ = (selector) => document.querySelector(selector);
let toastTimer = null;

// 在页面底部和固定提示条同时展示操作反馈
function showFeedback(text, kind = "neutral") {
  const message = $("#message");
  const toast = $("#saveToast");
  message.textContent = text;
  message.dataset.kind = kind;
  toast.textContent = text;
  toast.className = `save-toast visible ${kind}`;
  if (toastTimer) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toast.className = "save-toast";
  }, 3200);
}

// 将对象渲染为简单的键值状态表
function renderList(selector, values) {
  const list = $(selector);
  list.replaceChildren();
  for (const [key, value] of Object.entries(values || {})) {
    const wrapper = document.createElement("div");
    const term = document.createElement("dt");
    const detail = document.createElement("dd");
    term.textContent = key;
    detail.textContent = typeof value === "object" ? JSON.stringify(value) : String(value ?? "—");
    wrapper.append(term, detail);
    list.append(wrapper);
  }
}

// 更新连接状态徽标
function renderConnectionBadge(status) {
  const badge = $("#connectionBadge");
  const connected = Boolean(status?.link_reachable);
  badge.textContent = !status?.enabled ? "插件未启用" : connected ? "Link 已连接" : "Link 未连接";
  badge.className = connected ? "badge success" : status?.enabled ? "badge danger" : "badge neutral";
}

// 更新卡组选择列表并保留服务端当前值
function renderDecks(configuration) {
  const select = $("#deck");
  select.replaceChildren();
  for (const deck of configuration.available_decks || []) {
    const option = document.createElement("option");
    option.value = deck;
    option.textContent = deck;
    select.append(option);
  }
  select.value = configuration.agent?.deck || "";
}

// 将全部插件设置填入 AstrBot Pages 表单
function renderPluginSettings(settings) {
  $("#pluginEnabled").checked = Boolean(settings.enabled);
  $("#baseUrl").value = settings.base_url || "http://127.0.0.1:8765";
  $("#instanceName").value = settings.instance_name || "AstrBot";
  $("#apiToken").value = "";
  $("#apiTokenEnv").value = settings.api_token_env || "";
  $("#requestTimeout").value = settings.request_timeout ?? 15;
  $("#reconnectDelay").value = settings.reconnect_delay ?? 3;
  $("#heartbeatInterval").value = settings.heartbeat_interval ?? 10;
  $("#autoConnect").checked = Boolean(settings.auto_connect);
  $("#remoteAgentEnabled").checked = Boolean(settings.remote_agent_enabled);
  $("#agentGameChatEnabled").checked = Boolean(settings.agent_game_chat_enabled);
  $("#injectDuelSummary").checked = Boolean(settings.inject_duel_summary);
  $("#allowAgentDeckEdit").checked = Boolean(settings.allow_agent_deck_edit);
  $("#forwardGameChat").checked = Boolean(settings.forward_game_chat);
  $("#forwardLifecycle").checked = Boolean(settings.forward_lifecycle_events);
  $("#forwardErrors").checked = Boolean(settings.forward_decision_errors);
  $("#forwardSuggestions").checked = Boolean(settings.forward_chat_suggestions);
  $("#clearApiToken").checked = false;
  const badge = $("#tokenBadge");
  badge.textContent = settings.api_token_configured ? "令牌已配置" : "令牌未配置";
  badge.className = settings.api_token_configured ? "badge success" : "badge neutral";
}

// 刷新页面中的插件设置、Link 状态和模型信息
async function refresh() {
  try {
    const [status, settings] = await Promise.all([
      bridge.apiGet("link/status"),
      bridge.apiGet("link/settings"),
    ]);
    renderConnectionBadge(status);
    renderPluginSettings(settings);
    renderList("#statusData", {
      插件开关: status.enabled ? "已启用" : "未启用",
      Link服务: status.link_reachable ? "可达" : "不可达",
      事件流: status.event_stream_connected ? "已连接" : "未连接",
      对局任务: status.running ? "运行中" : "已停止",
      接管会话: status.owner_umo || "无",
      游戏决策总预算: status.runtime?.decision?.llm_time_budget != null
        ? `${status.runtime.decision.llm_time_budget} 秒`
        : "启动对局后可见",
      Core本地计算预算: status.runtime?.decision?.core_time_budget != null
        ? `${status.runtime.decision.core_time_budget} 秒`
        : "启动对局后可见",
      Core本局状态: status.runtime?.core_model?.circuit_breaker_reason
        ? `已熔断 · ${status.runtime.core_model.circuit_breaker_reason}`
        : "正常",
      服务地址: status.base_url,
      最近错误: status.last_error || "无",
    });
    if (status.link_reachable) {
      const [configuration, models] = await Promise.all([
        bridge.apiGet("link/configuration"),
        bridge.apiGet("link/models"),
      ]);
      renderList("#modelData", {
        当前选择: models.selection?.weights_path || "无",
        模型协议: models.selection?.protocol || "—",
        可用模型: (models.models || []).length,
        无效制品: (models.invalid || []).length,
      });
      renderDecks(configuration);
      $("#host").value = configuration.server?.host || "127.0.0.1";
      $("#port").value = configuration.server?.port || 7911;
      $("#name").value = configuration.agent?.name || "Galatea_AI";
      $("#coreTimeBudget").value = configuration.decision?.core_time_budget ?? 5;
      $("#decisionTimeBudget").value = configuration.decision?.llm_time_budget ?? 12;
      $("#preferSecond").checked = Boolean(configuration.agent?.prefer_second);
    } else {
      renderList("#modelData", { 状态: "连接 Link 后读取" });
    }
    showFeedback("已刷新");
  } catch (error) {
    renderConnectionBadge({ enabled: true, link_reachable: false });
    showFeedback(error.message || String(error), "error");
  }
}

// 保存 AstrBot 插件自身的全部 Link 设置
async function savePluginSettings(event) {
  event.preventDefault();
  try {
    const settings = await bridge.apiPost("link/settings/save", {
      enabled: $("#pluginEnabled").checked,
      base_url: $("#baseUrl").value.trim(),
      api_token: $("#apiToken").value.trim(),
      clear_api_token: $("#clearApiToken").checked,
      api_token_env: $("#apiTokenEnv").value.trim(),
      request_timeout: Number($("#requestTimeout").value),
      reconnect_delay: Number($("#reconnectDelay").value),
      heartbeat_interval: Number($("#heartbeatInterval").value),
      auto_connect: $("#autoConnect").checked,
      instance_name: $("#instanceName").value.trim(),
      forward_game_chat: $("#forwardGameChat").checked,
      forward_lifecycle_events: $("#forwardLifecycle").checked,
      forward_decision_errors: $("#forwardErrors").checked,
      forward_chat_suggestions: $("#forwardSuggestions").checked,
      remote_agent_enabled: $("#remoteAgentEnabled").checked,
      agent_game_chat_enabled: $("#agentGameChatEnabled").checked,
      inject_duel_summary: $("#injectDuelSummary").checked,
      allow_agent_deck_edit: $("#allowAgentDeckEdit").checked,
    });
    renderPluginSettings(settings);
    await refresh();
    showFeedback("AstrBot 插件设置已保存", "success");
  } catch (error) {
    showFeedback(error.message || String(error), "error");
  }
}

// 保存页面填写的远程决斗连接配置
async function saveConfiguration(event) {
  event.preventDefault();
  try {
    await bridge.apiPost("link/configuration/save", {
      server: {
        host: $("#host").value.trim(),
        port: Number($("#port").value),
        password: $("#password").value,
      },
      agent: {
        name: $("#name").value.trim(),
        deck: $("#deck").value,
        prefer_second: $("#preferSecond").checked,
      },
      decision: {
        agent_backend: "remote_astrbot",
        core_time_budget: Number($("#coreTimeBudget").value),
        llm_time_budget: Number($("#decisionTimeBudget").value),
      },
    });
    $("#password").value = "";
    await refresh();
    showFeedback("本次对局配置已保存到 Link 内存", "success");
  } catch (error) {
    showFeedback(error.message || String(error), "error");
  }
}

// 立即请求插件重新检查到 Link 的连接
async function checkConnection() {
  try {
    const status = await bridge.apiPost("link/connection/check", {});
    renderConnectionBadge(status);
    await refresh();
    showFeedback("Link 连接检查成功", "success");
  } catch (error) {
    renderConnectionBadge({ enabled: true, link_reachable: false });
    showFeedback(error.message || String(error), "error");
  }
}

const tabs = [$("#linkTab"), $("#settingsTab")];
let guessSettingsLoaded = false;
let guessSettingsBusy = false;

function selectTab(tab) {
  for (const button of tabs) {
    const selected = button === tab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    document.getElementById(button.getAttribute("aria-controls")).hidden = !selected;
  }
  if (tab === tabs[1] && !guessSettingsLoaded) updateGuessSettings();
}

async function updateGuessSettings(saving = false) {
  if (guessSettingsBusy) return;
  guessSettingsBusy = true;
  const form = $("#guessSettingsForm");
  const input = name => form.elements.namedItem(name);
  const controls = $("#guessControls");
  const save = $("#saveGuessSettings");
  const reload = $("#reloadGuessSettings");
  const status = $("#guessStatus");
  const payload = saving ? {
    default_mode: input("default_mode").value,
    timeout_minutes: input("timeout_minutes").valueAsNumber,
    max_guesses: input("max_guesses").valueAsNumber,
    database_path: input("database_path").value,
    show_card_image: input("show_card_image").checked,
    agent_feedback: input("agent_feedback").checked,
  } : null;
  controls.disabled = save.disabled = reload.disabled = true;
  status.removeAttribute("data-error");
  status.textContent = saving ? "保存中…" : "读取中…";
  try {
    const settings = saving
      ? await bridge.apiPost("guess-card/settings/save", payload)
      : await bridge.apiGet("guess-card/settings");
    for (const [name, value] of Object.entries(settings)) {
      const control = input(name);
      if (!control) continue;
      if (control.type === "checkbox") control.checked = value;
      else control.value = value;
    }
    guessSettingsLoaded = true;
    status.textContent = saving ? "已保存。时长、次数和题库从新一局起生效。" : "已载入设置。";
  } catch (error) {
    status.setAttribute("data-error", "");
    status.textContent = error.message || String(error);
  } finally {
    guessSettingsBusy = false;
    controls.disabled = save.disabled = !guessSettingsLoaded;
    reload.disabled = false;
  }
}

await bridge.ready();
$("#refreshButton").addEventListener("click", refresh);
$("#checkConnectionButton").addEventListener("click", checkConnection);
$("#pluginSettingsForm").addEventListener("submit", savePluginSettings);
$("#configurationForm").addEventListener("submit", saveConfiguration);
$("#guessSettingsForm").addEventListener("submit", event => {
  event.preventDefault();
  if (guessSettingsLoaded && event.currentTarget.reportValidity()) updateGuessSettings(true);
});
$("#reloadGuessSettings").addEventListener("click", () => updateGuessSettings());
for (const [index, tab] of tabs.entries()) {
  tab.addEventListener("click", () => selectTab(tab));
  tab.addEventListener("keydown", event => {
    const target = { ArrowLeft: 1 - index, ArrowRight: 1 - index, Home: 0, End: 1 }[event.key];
    if (target === undefined) return;
    event.preventDefault();
    selectTab(tabs[target]);
    tabs[target].focus();
  });
}
await refresh();
