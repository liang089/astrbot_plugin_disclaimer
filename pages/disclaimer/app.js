(function () {
  "use strict";
  var bridge = null;

  function $(id) { return document.getElementById(id); }

  function showToast(msg, isErr) {
    var t = $("toast");
    t.textContent = msg;
    t.className = "toast show" + (isErr ? " err" : "");
    clearTimeout(t._t);
    t._t = setTimeout(function () { t.className = "toast"; }, 3000);
  }

  var errLog = [];
  function showErrors() {
    var b = $("err-banner");
    if (errLog.length) {
      b.innerHTML = "⚠️ 部分数据加载失败，请检查插件是否已重载 / 浏览器控制台：<br>" + errLog.map(function (e) { return esc(e); }).join("<br>");
      b.classList.remove("hidden");
    } else {
      b.classList.add("hidden");
    }
  }
  function logError(tag, e) {
    errLog.push(tag + ": " + (e && e.message ? e.message : String(e)));
    showErrors();
  }

  function esc(s) {
    var d = document.createElement("div");
    d.textContent = (s == null ? "" : String(s));
    return d.innerHTML;
  }

  function fmtTime(ts) {
    return ts ? new Date(ts * 1000).toLocaleString() : "";
  }

  function confirmDialog(msg) {
    return new Promise(function (resolve) {
      $("confirm-msg").textContent = msg;
      $("confirm-overlay").classList.remove("hidden");
      function done(v) {
        $("confirm-overlay").classList.add("hidden");
        $("confirm-ok").removeEventListener("click", ok);
        $("confirm-cancel").removeEventListener("click", cancel);
        resolve(v);
      }
      function ok() { done(true); }
      function cancel() { done(false); }
      $("confirm-ok").addEventListener("click", ok);
      $("confirm-cancel").addEventListener("click", cancel);
    });
  }

  function waitBridge(timeoutMs) {
    return new Promise(function (resolve, reject) {
      var t0 = Date.now();
      (function poll() {
        if (window.AstrBotPluginPage) { resolve(window.AstrBotPluginPage); return; }
        if (Date.now() - t0 > (timeoutMs || 10000)) { reject(new Error("bridge 加载超时")); return; }
        setTimeout(poll, 100);
      })();
    });
  }

  async function loadConfig() {
    try {
      var c = await bridge.apiGet("config");
      $("enabled").checked = !!c.enabled;
      $("disclaimer-text").value = c.disclaimer_text || "";
      $("agree-keywords").value = c.agree_keywords || "";
      $("confirm-text").value = c.confirm_text || "";
      $("transfer-text").value = c.transfer_text || "";
      $("temp-denied-text").value = c.temp_chat_denied_text || "";
      $("use-temp-chat").checked = c.use_temp_chat !== false;
      $("block-llm").checked = c.block_llm !== false;
      $("reject-enabled").checked = c.reject_enabled !== false;
      $("reject-keywords").value = c.reject_keywords || "";
      $("reject-text").value = c.reject_text || "";
      $("reject-self-restore").checked = c.reject_self_restore !== false;
      $("max-concurrent").value = c.max_concurrent != null ? c.max_concurrent : 5;
      $("window-min").value = c.window_min != null ? c.window_min : 5;
      $("auto-scan").value = c.auto_scan_minutes != null ? c.auto_scan_minutes : 0;
      $("scan-delay").value = c.scan_delay_seconds != null ? c.scan_delay_seconds : 1;
    } catch (e) {
      logError("config", e); showToast("加载配置失败: " + e.message, true);
    }
  }

  async function saveConfig() {
    var btn = $("btn-save");
    btn.disabled = true;
    try {
      await bridge.apiPost("config", {
        enabled: $("enabled").checked,
        disclaimer_text: $("disclaimer-text").value,
        agree_keywords: $("agree-keywords").value.trim(),
        confirm_text: $("confirm-text").value,
        transfer_text: $("transfer-text").value,
        temp_chat_denied_text: $("temp-denied-text").value,
        use_temp_chat: $("use-temp-chat").checked,
        block_llm: $("block-llm").checked,
        reject_enabled: $("reject-enabled").checked,
        reject_keywords: $("reject-keywords").value.trim(),
        reject_text: $("reject-text").value,
        reject_self_restore: $("reject-self-restore").checked,
        max_concurrent: parseInt($("max-concurrent").value || "5", 10),
        window_min: parseInt($("window-min").value || "5", 10),
        auto_scan_minutes: parseInt($("auto-scan").value || "0", 10),
        scan_delay_seconds: parseFloat($("scan-delay").value || "1", 10)
      });
      showToast("配置已保存");
    } catch (e) {
      showToast("保存失败: " + e.message, true);
    } finally {
      btn.disabled = false;
    }
  }

  async function loadWhitelist() {
    var box = $("wl-list");
    try {
      var d = await bridge.apiGet("whitelist");
      var items = d.items || [];
      if (!items.length) { box.innerHTML = '<div class="empty">暂无白名单</div>'; return; }
      box.innerHTML = items.map(function (it) {
        var cls = it.type === "group" ? "t-group" : "t-user";
        var label = it.type === "group" ? "群聊" : "个人";
        return '<div class="wl-item">' +
          '<span class="wl-type ' + cls + '">' + label + '</span>' +
          '<span class="wl-id">' + esc(it.target_id) + '</span>' +
          '<span class="wl-note">' + esc(it.note) + '</span>' +
          '<span class="wl-time">' + fmtTime(it.created_at) + '</span>' +
          '<button class="btn small danger" data-del-type="' + esc(it.type) + '" data-del-id="' + esc(it.target_id) + '">删除</button>' +
          '</div>';
      }).join("");
    } catch (e) {
      box.innerHTML = '<div class="empty" style="color:#e74c3c">加载失败: ' + esc(e.message) + '</div>';
    }
  }

  async function addWhitelist() {
    var wtype = $("wl-type").value;
    var id = $("wl-id").value.trim();
    var note = $("wl-note").value.trim();
    if (!id) { showToast("请输入群号/QQ号", true); return; }
    try {
      await bridge.apiPost("whitelist", { type: wtype, target_id: id, note: note });
      $("wl-id").value = "";
      $("wl-note").value = "";
      showToast("白名单已添加");
      await loadWhitelist();
    } catch (e) {
      showToast("添加失败: " + e.message, true);
    }
  }

  function deleteWhitelist(type, id) {
    bridge.apiPost("whitelist/delete", { type: type, target_id: id }).then(function () {
      showToast("已删除");
      loadWhitelist();
    }).catch(function (e) {
      showToast("删除失败: " + e.message, true);
    });
  }

  async function loadRejected() {
    var box = $("rej-list");
    try {
      var d = await bridge.apiGet("rejected");
      var items = d.items || [];
      if (!items.length) { box.innerHTML = '<div class="empty">暂无拒绝记录</div>'; return; }
      box.innerHTML = items.map(function (it) {
        var src = it.source && it.source !== "private" ? "群 " + esc(it.source) : "私聊";
        return '<div class="wl-item">' +
          '<span class="wl-type t-rej">已拒绝</span>' +
          '<span class="wl-id">' + esc(it.user_id) + '</span>' +
          '<span class="wl-note">' + src + (it.times > 1 ? ' · 拒绝 ' + it.times + ' 次' : '') + '</span>' +
          '<span class="wl-time">' + fmtTime(it.rejected_at) + '</span>' +
          '<button class="btn small" data-unrej-id="' + esc(it.user_id) + '">解除</button>' +
          '</div>';
      }).join("");
    } catch (e) {
      box.innerHTML = '<div class="empty" style="color:#e74c3c">加载失败: ' + esc(e.message) + '</div>';
    }
  }

  async function addRejected() {
    var id = $("rej-id").value.trim();
    if (!id) { showToast("请输入QQ号", true); return; }
    try {
      await bridge.apiPost("rejected/add", { user_id: id, source: "manual" });
      $("rej-id").value = "";
      showToast("已标记为拒绝");
      await loadRejected();
      await loadStats();
    } catch (e) {
      showToast("标记失败: " + e.message, true);
    }
  }

  async function deleteRejected(uid) {
    var ok = await confirmDialog("确定解除用户 " + uid + " 的拒绝状态？解除后机器人会重新向其发送免责协议。");
    if (!ok) return;
    try {
      await bridge.apiPost("rejected/delete", { user_id: uid });
      showToast("已解除拒绝");
      await loadRejected();
      await loadStats();
    } catch (e) {
      showToast("解除失败: " + e.message, true);
    }
  }

  async function loadStats() {
    try {
      var s = await bridge.apiGet("stats");
      $("stat-agreed").textContent = s.agreed_count || 0;
      $("stat-rejected").textContent = s.rejected_count || 0;
      $("stat-pending").textContent = s.pending_count || 0;
      var slots = s.group_slots || {};
      var keys = Object.keys(slots);
      var box = $("group-slots");
      if (!keys.length) {
        box.innerHTML = '<p class="hint">当前无进行中的同意进程</p>';
        return;
      }
      box.innerHTML = keys.map(function (gid) {
        var g = slots[gid];
        var inGroup = g.group || 0;
        var priv = g.private || 0;
        return '<div class="slot-item">群 ' + esc(gid) + '：群内 ' + inGroup + ' 个进程' +
          (priv ? ' · 转私聊 ' + priv + ' 个' : '') + '</div>';
      }).join("");
    } catch (e) { logError("stats", e); }
  }

  async function revokeUser() {
    var uid = $("revoke-id").value.trim();
    if (!uid) { showToast("请输入QQ号", true); return; }
    var ok = await confirmDialog("确定撤销用户 " + uid + " 的同意记录？该用户将需要重新确认协议。");
    if (!ok) return;
    try {
      await bridge.apiPost("user/revoke", { user_id: uid });
      $("revoke-id").value = "";
      showToast("已撤销");
      await loadStats();
    } catch (e) {
      showToast("撤销失败: " + e.message, true);
    }
  }

  async function resetAll() {
    var ok = await confirmDialog("确定重置全部同意记录吗？所有用户都需要重新确认免责协议，此操作不可恢复！");
    if (!ok) return;
    try {
      await bridge.apiPost("reset", { confirm: "RESET" });
      showToast("已重置全部同意记录");
      await loadStats();
    } catch (e) {
      showToast("重置失败: " + e.message, true);
    }
  }

  async function init() {
    try {
      bridge = await waitBridge();
      await bridge.ready();
    } catch (e) {
      logError("bridge", e);
      showToast("无法连接插件后端: " + e.message, true);
      return;
    }
    $("btn-save").addEventListener("click", saveConfig);
    $("btn-refresh").addEventListener("click", function () {
      loadConfig(); loadWhitelist(); loadRejected(); loadStats();
    });
    $("btn-wl-add").addEventListener("click", addWhitelist);
    $("wl-list").addEventListener("click", function (e) {
      var btn = e.target.closest("button[data-del-type]");
      if (btn) deleteWhitelist(btn.dataset.delType, btn.dataset.delId);
    });
    $("btn-rej-add").addEventListener("click", addRejected);
    $("rej-list").addEventListener("click", function (e) {
      var btn = e.target.closest("button[data-unrej-id]");
      if (btn) deleteRejected(btn.dataset.unrejId);
    });
    $("btn-revoke").addEventListener("click", revokeUser);
    $("btn-reset").addEventListener("click", resetAll);

    await loadConfig();
    await loadWhitelist();
    await loadRejected();
    await loadStats();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
