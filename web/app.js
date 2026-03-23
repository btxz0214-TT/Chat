(function () {
  "use strict";

  const STORAGE_KEY = "phase-a-chat-history-v1";

  const sidebarEl = document.getElementById("sidebar");
  const chatListEl = document.getElementById("chat-list");
  const newChatBtn = document.getElementById("new-chat-btn");
  const messagesEl = document.getElementById("messages");
  const formEl = document.getElementById("composer-form");
  const inputEl = document.getElementById("user-input");
  const sendBtn = document.getElementById("send-btn");
  const stopBtn = document.getElementById("stop-btn");
  const modelEl = document.getElementById("model-select");

  /**
   * @type {{ id: string, title: string, updatedAt: number, messages: { role: string, content: string }[], titleBusy?: boolean, titleFromLlmDone?: boolean }[]}
   */
  let chats = [];
  /** @type {string | null} */
  let activeChatId = null;

  /** @type {AbortController | null} */
  let abortController = null;

  function genId() {
    if (typeof crypto !== "undefined" && crypto.randomUUID) {
      return crypto.randomUUID();
    }
    return "chat-" + Date.now() + "-" + Math.random().toString(36).slice(2, 9);
  }

  function escapeHtml(text) {
    const d = document.createElement("div");
    d.textContent = text;
    return d.innerHTML;
  }

  function renderMarkdown(raw) {
    if (typeof marked !== "undefined" && marked.parse) {
      const html = marked.parse(raw, { breaks: true, gfm: true });
      if (typeof DOMPurify !== "undefined") {
        return DOMPurify.sanitize(html, { USE_PROFILES: { html: true } });
      }
      return html;
    }
    return escapeHtml(raw).replace(/\n/g, "<br>");
  }

  function messageContentToString(content) {
    if (content == null) return "";
    if (typeof content === "string") return content;
    if (Array.isArray(content)) {
      return content
        .map(function (part) {
          if (!part || typeof part !== "object") return "";
          if (typeof part.text === "string") return part.text;
          if (part.type === "text" && typeof part.text === "string") return part.text;
          return "";
        })
        .join("");
    }
    if (typeof content === "object" && typeof content.text === "string") {
      return content.text;
    }
    return String(content);
  }

  function countUserAssistant(messages) {
    let users = 0;
    let assistants = 0;
    for (let i = 0; i < messages.length; i++) {
      if (messages[i].role === "user") users++;
      else if (messages[i].role === "assistant") assistants++;
    }
    return { users: users, assistants: assistants };
  }

  function chatsForStorage() {
    return chats.map(function (c) {
      return {
        id: c.id,
        title: c.title,
        updatedAt: c.updatedAt,
        messages: c.messages,
        titleFromLlmDone: !!c.titleFromLlmDone,
      };
    });
  }

  function loadPersisted() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return;
      const data = JSON.parse(raw);
      if (!data || !Array.isArray(data.chats)) return;
      chats = data.chats.map(function (c) {
        const title = typeof c.title === "string" ? c.title : "新对话";
        const msgs = Array.isArray(c.messages)
          ? c.messages.filter(function (m) {
              return (
                m &&
                (m.role === "user" || m.role === "assistant") &&
                typeof m.content === "string"
              );
            })
          : [];
        const sealed =
          typeof c.titleFromLlmDone === "boolean" ? c.titleFromLlmDone : false;
        return {
          id: String(c.id),
          title: title,
          updatedAt: typeof c.updatedAt === "number" ? c.updatedAt : Date.now(),
          messages: msgs,
          titleBusy: false,
          titleRefreshRunning: false,
          titleFromLlmDone: sealed,
        };
      });
      activeChatId =
        typeof data.activeChatId === "string" &&
        chats.some(function (x) {
          return x.id === data.activeChatId;
        })
          ? data.activeChatId
          : null;
    } catch (e) {
      chats = [];
      activeChatId = null;
    }
  }

  function savePersisted() {
    try {
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          v: 1,
          activeChatId: activeChatId,
          chats: chatsForStorage(),
        })
      );
    } catch (e) {
      /* quota or private mode */
    }
  }

  function getActiveChat() {
    if (!activeChatId) return null;
    return chats.find(function (c) {
      return c.id === activeChatId;
    }) || null;
  }

  function messagesForApi(chat) {
    return chat.messages.filter(function (m) {
      return m.role === "user" || m.role === "assistant";
    });
  }

  function buildTitleContextSnippet(chat) {
    const max = 3500;
    const lines = [];
    let total = 0;
    const ms = chat.messages;
    for (let i = 0; i < ms.length && total < max; i++) {
      const prefix = ms[i].role === "user" ? "User" : "Assistant";
      const rest = max - total;
      const chunk =
        ms[i].content.length <= rest ? ms[i].content : ms[i].content.slice(0, rest) + "…";
      lines.push(prefix + ": " + chunk);
      total += chunk.length + 12;
    }
    return lines.join("\n\n");
  }

  /** 模型失败时的兜底：首条用户问题截断（比「对话」更有信息量） */
  function fallbackTitleFromChat(chat) {
    const u = chat.messages.find(function (m) {
      return m.role === "user";
    });
    if (!u || !u.content) {
      return "新对话";
    }
    let s = u.content.replace(/\s+/g, " ").trim();
    if (s.length > 36) {
      s = s.slice(0, 35).trim() + "…";
    }
    return s || "新对话";
  }

  /** 模型或历史里无意义的标题，应用首问兜底 */
  function isWeakTitle(t) {
    if (t == null || typeof t !== "string") {
      return true;
    }
    const x = t.trim();
    if (x.length === 0) {
      return true;
    }
    const lower = x.toLowerCase();
    const bad = [
      "对话",
      "新对话",
      "聊天",
      "无标题",
      "标题",
      "chat",
      "chats",
      "conversation",
      "untitled",
      "title",
    ];
    for (let bi = 0; bi < bad.length; bi++) {
      if (x === bad[bi] || lower === bad[bi]) {
        return true;
      }
    }
    return false;
  }

  function cleanModelTitleText(t) {
    if (!t) {
      return "";
    }
    t = t.split(/\r?\n/)[0].trim();
    t = t.replace(/^(标题|题目|Title)\s*[:：]\s*/i, "").trim();
    while (t.length > 0) {
      const first = t.charAt(0);
      const last = t.charAt(t.length - 1);
      const stripFirst =
        first === '"' ||
        first === "'" ||
        first === "\u201c" ||
        first === "\u2018" ||
        first === "「" ||
        first === "『";
      const stripLast =
        last === '"' ||
        last === "'" ||
        last === "\u201d" ||
        last === "\u2019" ||
        last === "」" ||
        last === "』";
      if (!stripFirst && !stripLast) {
        break;
      }
      if (stripFirst) {
        t = t.slice(1).trim();
      }
      if (stripLast && t.length > 0) {
        t = t.slice(0, -1).trim();
      }
    }
    t = t.replace(/\s+/g, " ");
    if (t.length > 48) {
      t = t.slice(0, 47).trim() + "…";
    }
    return t;
  }

  function extractTitleFromCompletionPayload(data) {
    const choice = (data.choices && data.choices[0]) || {};
    const msg = choice.message || {};
    let t = messageContentToString(msg.content);
    if (!t && msg.refusal) {
      t = String(msg.refusal);
    }
    return cleanModelTitleText(t);
  }

  /**
   * 首轮问答后只调用一次：生成侧栏标题（不写回对话历史）。已执行过则直接 return。
   */
  function refreshChatTitle(chatId, model) {
    const chat = chats.find(function (c) {
      return c.id === chatId;
    });
    if (!chat || chat.messages.length < 2) return;
    if (chat.titleFromLlmDone || chat.titleRefreshRunning) return;

    chat.titleRefreshRunning = true;
    chat.titleBusy = true;
    savePersisted();
    renderSidebar();

    const snippet = buildTitleContextSnippet(chat);
    const body = {
      model: model,
      stream: false,
      agent_loop: false,
      max_tokens: 256,
      temperature: 0.25,
      messages: [
        {
          role: "system",
          content:
            "你是会话标题生成器。只输出一行标题文字：不要引号、不要解释、不要「标题：」等前缀。\n" +
            "中文约 4～20 个字；英文约 3～10 个词。根据 User/Assistant 对话概括主题。\n" +
            "若用户主要用中文提问，请用中文写标题。",
        },
        {
          role: "user",
          content: "请为下面这段对话生成一个简短标题（仅一行）：\n\n" + snippet,
        },
      ],
    };

    function sealAndIdle(c2) {
      if (!c2) return;
      c2.titleRefreshRunning = false;
      c2.titleFromLlmDone = true;
      c2.titleBusy = false;
    }

    function finishWithFallback(c2) {
      if (!c2) return;
      sealAndIdle(c2);
      c2.title = fallbackTitleFromChat(c2);
      c2.updatedAt = Date.now();
      savePersisted();
      renderSidebar();
    }

    fetch("/v1/chat/completions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    })
      .then(function (res) {
        return res.text().then(function (raw) {
          return { res: res, raw: raw };
        });
      })
      .then(function (_ref) {
        const res = _ref.res;
        const raw = _ref.raw;
        const c2 = chats.find(function (c) {
          return c.id === chatId;
        });
        if (!c2) return;

        if (!res.ok) {
          finishWithFallback(c2);
          return;
        }

        let data;
        try {
          data = JSON.parse(raw);
        } catch (e) {
          finishWithFallback(c2);
          return;
        }

        let t = extractTitleFromCompletionPayload(data);
        sealAndIdle(c2);
        if (!t || isWeakTitle(t)) {
          c2.title = fallbackTitleFromChat(c2);
        } else {
          c2.title = t;
        }
        c2.updatedAt = Date.now();
        savePersisted();
        renderSidebar();
      })
      .catch(function () {
        const c2 = chats.find(function (c) {
          return c.id === chatId;
        });
        finishWithFallback(c2);
      });
  }

  function scrollToBottom() {
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  /**
   * @param {number} messageIndex index in chat.messages (must be a user message)
   */
  function appendUserBubbleToDom(text, messageIndex) {
    const wrap = document.createElement("div");
    wrap.className = "msg-user-wrap";

    const actions = document.createElement("div");
    actions.className = "msg-user-actions";
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn-msg-edit";
    editBtn.textContent = "编辑";
    editBtn.setAttribute("aria-label", "编辑此问题并重新发送");
    (function (idx) {
      editBtn.addEventListener("click", function () {
        beginEditUserMessage(idx);
      });
    })(messageIndex);
    actions.appendChild(editBtn);

    const div = document.createElement("div");
    div.className = "msg user";
    const body = document.createElement("div");
    body.className = "msg-user-body";
    body.textContent = text;
    div.appendChild(body);

    wrap.appendChild(div);
    wrap.appendChild(actions);
    messagesEl.appendChild(wrap);
    return wrap;
  }

  function appendAssistantBubbleToDom(markdownRaw) {
    const div = document.createElement("div");
    div.className = "msg assistant";
    const inner = document.createElement("div");
    inner.className = "md";
    inner.innerHTML = renderMarkdown(markdownRaw || "（无正文）");
    div.appendChild(inner);
    messagesEl.appendChild(div);
  }

  function appendErrorBubbleToDom(text) {
    const div = document.createElement("div");
    div.className = "msg error";
    div.textContent = text;
    messagesEl.appendChild(div);
  }

  function appendThinkingBubble() {
    const div = document.createElement("div");
    div.className = "msg thinking";
    div.dataset.role = "thinking";
    div.innerHTML =
      '<span class="thinking-dots" aria-label="正在思考"><span></span><span></span><span></span></span> 正在思考…';
    messagesEl.appendChild(div);
    scrollToBottom();
  }

  function removeThinkingBubble() {
    const t = messagesEl.querySelector('.msg.thinking[data-role="thinking"]');
    if (t) t.remove();
  }

  function beginEditUserMessage(messageIndex) {
    if (abortController) return;
    const ch = getActiveChat();
    if (!ch || !ch.messages[messageIndex] || ch.messages[messageIndex].role !== "user") {
      return;
    }
    const content = ch.messages[messageIndex].content;
    ch.messages.splice(messageIndex);
    if (ch.messages.length === 0) {
      ch.title = "新对话";
      ch.titleFromLlmDone = false;
      ch.titleRefreshRunning = false;
    }
    ch.updatedAt = Date.now();
    savePersisted();
    renderSidebar();
    renderMessagesFromActive();
    inputEl.value = content;
    inputEl.focus();
  }

  function setEditButtonsDisabled(disabled) {
    const btns = messagesEl.querySelectorAll(".btn-msg-edit");
    for (let i = 0; i < btns.length; i++) {
      btns[i].disabled = disabled;
    }
  }

  function renderMessagesFromActive() {
    messagesEl.innerHTML = "";
    const chat = getActiveChat();
    if (!chat || chat.messages.length === 0) {
      messagesEl.innerHTML =
        '<p class="empty-hint">在下方输入问题，按 Enter 发送（Shift+Enter 换行）。</p>';
      return;
    }
    for (let i = 0; i < chat.messages.length; i++) {
      const m = chat.messages[i];
      if (m.role === "user") {
        appendUserBubbleToDom(m.content, i);
      } else if (m.role === "assistant") {
        appendAssistantBubbleToDom(m.content);
      }
    }
    scrollToBottom();
  }

  function renderSidebar() {
    chatListEl.innerHTML = "";
    const sorted = chats.slice().sort(function (a, b) {
      return b.updatedAt - a.updatedAt;
    });
    for (let i = 0; i < sorted.length; i++) {
      const c = sorted[i];
      const li = document.createElement("li");
      li.className = "chat-row";
      const itemBtn = document.createElement("button");
      itemBtn.type = "button";
      itemBtn.className = "chat-item" + (c.id === activeChatId ? " is-active" : "");
      itemBtn.setAttribute("role", "option");
      itemBtn.setAttribute("aria-selected", c.id === activeChatId ? "true" : "false");
      const counts = countUserAssistant(c.messages);
      const titleDisplay = c.titleBusy
        ? "生成标题中…"
        : c.title && c.title.trim()
          ? c.title
          : "新对话";
      itemBtn.innerHTML =
        '<span class="chat-item-title">' +
        escapeHtml(titleDisplay) +
        "</span>" +
        '<span class="chat-item-meta">用户 ' +
        counts.users +
        " · 助手 " +
        counts.assistants +
        "</span>";
      (function (id) {
        itemBtn.addEventListener("click", function () {
          selectChat(id);
        });
      })(c.id);

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "chat-delete";
      delBtn.setAttribute("aria-label", "删除此对话");
      delBtn.textContent = "×";
      (function (id) {
        delBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          deleteChat(id);
        });
      })(c.id);

      li.appendChild(itemBtn);
      li.appendChild(delBtn);
      chatListEl.appendChild(li);
    }
  }

  function createNewChat() {
    if (abortController) return;
    const id = genId();
    const chat = {
      id: id,
      title: "新对话",
      updatedAt: Date.now(),
      messages: [],
      titleBusy: false,
      titleRefreshRunning: false,
      titleFromLlmDone: false,
    };
    chats.push(chat);
    activeChatId = id;
    savePersisted();
    renderSidebar();
    renderMessagesFromActive();
    inputEl.focus();
  }

  function selectChat(id) {
    if (abortController) return;
    if (!chats.some(function (c) {
      return c.id === id;
    })) {
      return;
    }
    activeChatId = id;
    savePersisted();
    renderSidebar();
    renderMessagesFromActive();
    inputEl.focus();
  }

  function deleteChat(id) {
    if (abortController) return;
    const idx = chats.findIndex(function (c) {
      return c.id === id;
    });
    if (idx === -1) return;
    chats.splice(idx, 1);
    if (chats.length === 0) {
      const nid = genId();
      chats.push({
        id: nid,
        title: "新对话",
        updatedAt: Date.now(),
        messages: [],
        titleBusy: false,
        titleRefreshRunning: false,
        titleFromLlmDone: false,
      });
      activeChatId = nid;
    } else if (activeChatId === id) {
      const sorted = chats.slice().sort(function (a, b) {
        return b.updatedAt - a.updatedAt;
      });
      activeChatId = sorted[0].id;
    }
    savePersisted();
    renderSidebar();
    renderMessagesFromActive();
    inputEl.focus();
  }

  /** @param {boolean} busy */
  function setBusy(busy) {
    inputEl.disabled = busy;
    modelEl.disabled = busy;
    sendBtn.disabled = busy;
    sendBtn.classList.toggle("is-hidden", busy);
    stopBtn.classList.toggle("is-hidden", !busy);
    stopBtn.disabled = !busy;
    sidebarEl.classList.toggle("is-busy", busy);
    setEditButtonsDisabled(busy);
  }

  stopBtn.addEventListener("click", function () {
    if (abortController) {
      abortController.abort();
    }
  });

  newChatBtn.addEventListener("click", function () {
    createNewChat();
  });

  async function sendMessage() {
    const text = inputEl.value.trim();
    if (!text) return;
    if (abortController) return;

    const chat = getActiveChat();
    if (!chat) {
      createNewChat();
    }
    const ch = getActiveChat();
    if (!ch) return;

    const pendingText = text;
    const model = modelEl.value || "gpt-5";

    ch.messages.push({ role: "user", content: text });
    ch.updatedAt = Date.now();
    savePersisted();
    renderSidebar();

    inputEl.value = "";
    const emptyHint = messagesEl.querySelector(".empty-hint");
    if (emptyHint) emptyHint.remove();
    const userIdx = ch.messages.length - 1;
    const userBubbleEl = appendUserBubbleToDom(text, userIdx);

    abortController = new AbortController();
    const signal = abortController.signal;

    setBusy(true);
    appendThinkingBubble();

    function rollbackUserTurn() {
      removeThinkingBubble();
      if (userBubbleEl && userBubbleEl.parentNode) {
        userBubbleEl.remove();
      }
      if (ch.messages.length && ch.messages[ch.messages.length - 1].role === "user") {
        ch.messages.pop();
      }
      if (ch.messages.length === 0) {
        ch.title = "新对话";
        ch.titleFromLlmDone = false;
        ch.titleRefreshRunning = false;
        messagesEl.innerHTML =
          '<p class="empty-hint">在下方输入问题，按 Enter 发送（Shift+Enter 换行）。</p>';
      }
      ch.updatedAt = Date.now();
      savePersisted();
      renderSidebar();
    }

    try {
      const res = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          model: model,
          stream: false,
          messages: messagesForApi(ch),
        }),
        signal: signal,
      });

      const rawText = await res.text();
      let data;
      try {
        data = JSON.parse(rawText);
      } catch {
        rollbackUserTurn();
        appendErrorBubbleToDom(
          "响应不是合法 JSON（HTTP " + res.status + "）：" + rawText.slice(0, 400)
        );
        return;
      }

      if (!res.ok) {
        rollbackUserTurn();
        const detail =
          data.detail != null
            ? typeof data.detail === "string"
              ? data.detail
              : JSON.stringify(data.detail)
            : rawText.slice(0, 500);
        appendErrorBubbleToDom("请求失败（" + res.status + "）：" + detail);
        return;
      }

      const choice = (data.choices && data.choices[0]) || {};
      const msg = choice.message || {};
      const assistantText = messageContentToString(msg.content);

      removeThinkingBubble();
      appendAssistantBubbleToDom(assistantText);
      ch.messages.push({ role: "assistant", content: assistantText });
      ch.updatedAt = Date.now();
      savePersisted();
      renderSidebar();

      const assistantCount = ch.messages.filter(function (m) {
        return m.role === "assistant";
      }).length;
      if (assistantCount === 1) {
        ch.title = fallbackTitleFromChat(ch);
        savePersisted();
        renderSidebar();
        refreshChatTitle(ch.id, model);
      }
    } catch (e) {
      if (e && e.name === "AbortError") {
        rollbackUserTurn();
        inputEl.value = pendingText;
      } else {
        rollbackUserTurn();
        appendErrorBubbleToDom("网络错误：" + (e && e.message ? e.message : String(e)));
      }
    } finally {
      abortController = null;
      setBusy(false);
      inputEl.focus();
    }
  }

  formEl.addEventListener("submit", function (e) {
    e.preventDefault();
    sendMessage();
  });

  inputEl.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      sendMessage();
    }
  });

  function init() {
    loadPersisted();
    let repairedLegacy = false;
    for (let ri = 0; ri < chats.length; ri++) {
      const c = chats[ri];
      if (c.messages.length < 2) {
        continue;
      }
      if (isWeakTitle(c.title)) {
        c.title = fallbackTitleFromChat(c);
        c.titleFromLlmDone = true;
        repairedLegacy = true;
        continue;
      }
      if (!c.titleFromLlmDone) {
        c.titleFromLlmDone = true;
        repairedLegacy = true;
      }
    }
    if (repairedLegacy) {
      savePersisted();
    }
    if (chats.length === 0) {
      chats.push({
        id: genId(),
        title: "新对话",
        updatedAt: Date.now(),
        messages: [],
        titleBusy: false,
        titleRefreshRunning: false,
        titleFromLlmDone: false,
      });
    }
    if (
      !activeChatId ||
      !chats.some(function (c) {
        return c.id === activeChatId;
      })
    ) {
      activeChatId = chats[0].id;
    }
    savePersisted();
    renderSidebar();
    renderMessagesFromActive();
  }

  init();
})();
