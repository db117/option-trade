import { createApp, computed, onMounted, onUnmounted, ref } from "./vue.js";

const currency = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" });
const decimal = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 4 });
const percent = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 2 });
const statuses = {
  connecting: "连接中",
  connected: "已连接",
  disconnected: "行情已断开",
  error: "行情连接异常",
  subscription_error: "行情订阅失败",
};

createApp({
  setup() {
    const state = ref(null);
    const connected = ref(false);
    const error = ref("");
    const capitalEditing = ref(false);
    const capitalInput = ref("");
    const positionInput = ref(null);
    const saving = ref(false);
    let socket;
    let retry;
    let stopped = false;
    const connectionLabel = computed(() => connected.value
      ? statuses[state.value?.market.status] ?? "连接中"
      : "等待看板更新");

    async function request(path, method, body) {
      const response = await fetch(path, {
        method,
        ...(body === undefined ? {} : {
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }),
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new Error(typeof payload.detail === "string" ? payload.detail : "请求失败，请检查录入内容或重试。");
      }
      return response;
    }

    function connect() {
      const protocol = location.protocol === "https:" ? "wss:" : "ws:";
      socket = new WebSocket(`${protocol}//${location.host}/ws`);
      socket.onmessage = (event) => {
        state.value = JSON.parse(event.data);
        connected.value = true;
      };
      socket.onclose = () => {
        connected.value = false;
        if (!stopped) retry = setTimeout(connect, 1000);
      };
    }

    onMounted(connect);
    onUnmounted(() => {
      stopped = true;
      clearTimeout(retry);
      socket?.close();
    });

    async function mutate(operation) {
      saving.value = true;
      error.value = "";
      try {
        await operation();
      } catch (failure) {
        error.value = failure.message;
      } finally {
        saving.value = false;
      }
    }

    function editCapital() {
      error.value = "";
      capitalInput.value = state.value?.capital ?? "";
      capitalEditing.value = true;
    }

    function saveCapital() {
      return mutate(async () => {
        await request("/api/capital", "PUT", { capital: capitalInput.value === "" ? null : capitalInput.value });
        capitalEditing.value = false;
      });
    }

    function editPosition(position) {
      error.value = "";
      positionInput.value = position ? {
        id: position.id, instrument: position.instrument, quantity: position.quantity,
        side: position.side, entry_price: position.entry_price,
      } : { instrument: state.value.contract.instrument, quantity: 1, side: "long", entry_price: "" };
    }

    function savePosition() {
      const { id, ...position } = positionInput.value;
      return mutate(async () => {
        await request(id ? `/api/positions/${id}` : "/api/positions", id ? "PUT" : "POST", {
          ...position, exchange: state.value.contract.exchange,
        });
        positionInput.value = null;
      });
    }

    function removePosition(position) {
      if (!window.confirm(`移除 ${position.instrument} 的这笔持仓？`)) return;
      return mutate(async () => {
        await request(`/api/positions/${position.id}`, "DELETE");
        if (positionInput.value?.id === position.id) positionInput.value = null;
      });
    }

    const displayDay = (day) => /^\d{8}$/.test(day) ? `${day.slice(0, 4)}-${day.slice(4, 6)}-${day.slice(6)}` : day;
    return {
      state, connected, error, capitalEditing, capitalInput, positionInput, saving, connectionLabel,
      editCapital, saveCapital, editPosition, savePosition, removePosition, displayDay,
      money: (value) => value == null ? "—" : currency.format(value),
      percentage: (value) => value == null ? "—" : percent.format(value),
      quoteNumber: (value) => value == null ? "—" : decimal.format(value),
      pnlClass: (value) => Number(value) > 0 ? "gain" : Number(value) < 0 ? "loss" : "",
      quoteDate: (quote) => quote ? [displayDay(quote.action_day), quote.time].filter(Boolean).join(" ") : "—",
    };
  },
}).mount("#dashboard");
