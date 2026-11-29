import {computed, createApp, onMounted, onUnmounted, ref} from "./vue.js";

const currency = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" });
const decimal = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 5 });
const leverage = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2});
const greekFields = [
  {label: "Delta", key: "delta"},
  {label: "Gamma", key: "gamma"},
  {label: "Theta", key: "theta"},
  {label: "Vega", key: "vega"},
];
const percent = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 2 });
const statuses = {
  connecting: "连接中",
  connected: "已连接",
  disconnected: "行情已断开",
  error: "行情连接异常",
  subscription_error: "行情订阅失败",
};
const snapshotStatuses = {
  idle: "等待持仓",
  connecting: "读取中",
  connected: "报价可用",
  error: "更新失败",
  no_quotes: "暂无报价",
};

createApp({
  setup() {
    const state = ref(null);
    const connected = ref(false);
    const error = ref("");
    const capitalEditing = ref(false);
    const capitalInput = ref("");
    const positionInput = ref(null);
    const exchanges = ref([]);
    const products = ref([]);
    const contracts = ref([]);
    const productMessage = ref("");
    const contractMessage = ref("");
    const productsLoading = ref(false);
    const contractsLoading = ref(false);
    const saving = ref(false);
    let socket;
    let retry;
    let stopped = false;
    function connectionLabel(feed) {
      if (!connected.value) return "等待看板更新";
      const labels = feed.mode === "latest" ? snapshotStatuses : statuses;
      return labels[feed.status] ?? "等待报价";
    }
    const months = computed(() => [...new Set(contracts.value.map((item) => item.month))]);
    const listedContracts = computed(() => contracts.value.filter((item) => item.month === positionInput.value?.month));
    const selectedContract = computed(() => listedContracts.value.find((item) => item.instrument === positionInput.value?.instrument));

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
        // 行情刷新只替换看板快照。录入表单使用独立草稿，避免覆盖用户正在输入的内容。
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

    async function loadExchanges() {
      if (exchanges.value.length) return;
      try {
        exchanges.value = await (await request("/api/contracts/exchanges", "GET")).json();
      } catch {
        error.value = "无法加载交易所，请重新打开录入表单。";
      }
    }

    async function loadProducts(draft) {
      const exchange = draft.exchange;
      // 用户可能已经切换交易所或关闭表单。过期响应不能填到当前选择中。
      const current = () => positionInput.value === draft && draft.exchange === exchange;
      products.value = [];
      productMessage.value = "";
      productsLoading.value = true;
      try {
        const query = new URLSearchParams({ exchange });
        const result = await (await request(`/api/contracts/products?${query}`, "GET")).json();
        if (!current()) return;
        products.value = result.items;
      } catch {
        if (current()) productMessage.value = "无法加载品种，请重试。";
      } finally {
        if (current()) productsLoading.value = false;
      }
    }

    async function loadContracts(draft) {
      const { exchange, product } = draft;
      const current = () => positionInput.value === draft && draft.exchange === exchange && draft.product === product;
      contracts.value = [];
      contractMessage.value = "";
      contractsLoading.value = true;
      try {
        const query = new URLSearchParams({ exchange, product });
        const result = await (await request(`/api/contracts?${query}`, "GET")).json();
        if (!current()) return;
        contracts.value = result.items;
        contractMessage.value = result.unavailable ? "OpenCTP 暂不可用。当前显示本地可用的合约。"
          : result.items.length ? "" : "该品种没有可用的合约。";
      } catch {
        if (current()) contractMessage.value = "无法加载合约，请重试。";
      } finally {
        if (current()) contractsLoading.value = false;
      }
    }

    function exchangeChanged() {
      const draft = positionInput.value;
      draft.product = "";
      productChanged();
      if (draft.exchange) void loadProducts(draft);
    }

    function productChanged() {
      const draft = positionInput.value;
      draft.month = "";
      draft.instrument = "";
      contracts.value = [];
      contractMessage.value = "";
      contractsLoading.value = false;
      if (draft.product) void loadContracts(draft);
    }

    function editPosition(position) {
      error.value = "";
      products.value = [];
      contracts.value = [];
      productMessage.value = "";
      contractMessage.value = "";
      productsLoading.value = false;
      contractsLoading.value = false;
      positionInput.value = position ? {
        id: position.id, exchange: position.exchange, product: position.product, month: position.month,
        instrument: position.instrument, quantity: position.quantity, side: position.side, entry_price: position.entry_price,
      } : { exchange: "", product: "", month: "", instrument: "", quantity: 1, side: "long", entry_price: "" };
      void loadExchanges();
      if (position) {
        void loadProducts(positionInput.value);
        void loadContracts(positionInput.value);
      }
    }

    function savePosition() {
      if (!selectedContract.value) return;
      const { id, exchange, instrument, side, quantity, entry_price } = positionInput.value;
      return mutate(async () => {
        await request(id ? `/api/positions/${id}` : "/api/positions", id ? "PUT" : "POST", {
          exchange, instrument, side, quantity, entry_price,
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
      exchanges, products, months, listedContracts, selectedContract, productsLoading, contractsLoading,
      productMessage, contractMessage, exchangeChanged, productChanged, loadProducts, loadContracts,
      money: (value) => value == null ? "—" : currency.format(value),
      percentage: (value) => value == null ? "—" : percent.format(value),
      quoteNumber: (value) => value == null ? "—" : decimal.format(value),
      greekFields,
      leverageNumber: (value) => value == null ? "—" : `${leverage.format(value)} 倍`,
      pnlClass: (value) => Number(value) > 0 ? "gain" : Number(value) < 0 ? "loss" : "",
      quoteDate: (quote) => quote ? [displayDay(quote.action_day), quote.time].filter(Boolean).join(" ") : "—",
    };
  },
}).mount("#dashboard");
