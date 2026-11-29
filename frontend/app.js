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
  // 初始化看板状态、持仓录入草稿和模板需要的操作。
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
    // 先判断看板连接是否可用，再按行情模式解释该路行情的状态。
    function connectionLabel(feed) {
      if (!connected.value) return "等待看板更新";
      const labels = feed.mode === "latest" ? snapshotStatuses : statuses;
      return labels[feed.status] ?? "等待报价";
    }
    // 从当前品种的合约中提取月份选项，合并重复月份。
    const months = computed(() => [...new Set(contracts.value.map((item) => item.month))]);
    // 合约下拉只显示当前所选月份的合约。
    const listedContracts = computed(() => contracts.value.filter((item) => item.month === positionInput.value?.month));
    // 用草稿的合约代码找出当前选项，供显示合约详情和判断能否保存。
    const selectedContract = computed(() => listedContracts.value.find((item) => item.instrument === positionInput.value?.instrument));

    // 发送 HTTP 请求，有请求体时编码为 JSON，失败时优先显示后端消息。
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

    // 建立看板的 WebSocket，按当前页面协议选择 ws 或 wss。
    function connect() {
      const protocol = location.protocol === "https:" ? "wss:" : "ws:";
      socket = new WebSocket(`${protocol}//${location.host}/ws`);
      socket.onmessage = (event) => {
        // 行情刷新只替换看板快照。录入表单使用独立草稿，避免覆盖用户正在输入的内容。
        state.value = JSON.parse(event.data);
        connected.value = true;
      };
      // 连接断开后更新状态，页面仍在使用时延时重连。
      socket.onclose = () => {
        connected.value = false;
        if (!stopped) retry = setTimeout(connect, 1000);
      };
    }

    // 挂载时开始推送，卸载时关闭连接并取消计划中的重连。
    onMounted(connect);
    onUnmounted(() => {
      stopped = true;
      clearTimeout(retry);
      socket?.close();
    });

    // 为本金和持仓写入统一管理保存状态和错误提示。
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

    // 用最近一帧的本金初始化编辑草稿。
    function editCapital() {
      error.value = "";
      capitalInput.value = state.value?.capital ?? "";
      capitalEditing.value = true;
    }

    // 保存手录本金。输入为空时提交 null 清除本金。
    function saveCapital() {
      return mutate(async () => {
        await request("/api/capital", "PUT", { capital: capitalInput.value === "" ? null : capitalInput.value });
        capitalEditing.value = false;
      });
    }

    // 首次打开录入表单时加载交易所，成功后在页面内复用。
    async function loadExchanges() {
      if (exchanges.value.length) return;
      try {
        exchanges.value = await (await request("/api/contracts/exchanges", "GET")).json();
      } catch {
        error.value = "无法加载交易所，请重新打开录入表单。";
      }
    }

    // 根据草稿中的交易所加载品种，并更新该下拉的加载和错误状态。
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

    // 加载当前交易所和品种的合约，向用户提示本地目录是否可用。
    async function loadContracts(draft) {
      const { exchange, product } = draft;
      // 请求期间用户可以切换品种或关闭表单，只接收仍对应当前选择的结果。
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

    // 切换交易所后清理旧品种及下级选择，再加载新交易所的品种。
    function exchangeChanged() {
      const draft = positionInput.value;
      draft.product = "";
      productChanged();
      if (draft.exchange) void loadProducts(draft);
    }

    // 切换品种后清除月份、合约和旧提示，再为新品种加载合约。
    function productChanged() {
      const draft = positionInput.value;
      draft.month = "";
      draft.instrument = "";
      contracts.value = [];
      contractMessage.value = "";
      contractsLoading.value = false;
      if (draft.product) void loadContracts(draft);
    }

    // 打开持仓表单。编辑时复制已有持仓到独立草稿，新建时使用默认值。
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

    // 根据草稿是否有 ID 选择新增或更新接口，保存成功后关闭表单。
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

    // 确认后移除持仓。若该持仓正在编辑，一并关闭对应表单。
    function removePosition(position) {
      if (!window.confirm(`移除 ${position.instrument} 的这笔持仓？`)) return;
      return mutate(async () => {
        await request(`/api/positions/${position.id}`, "DELETE");
        if (positionInput.value?.id === position.id) positionInput.value = null;
      });
    }

    // 将行情的八位日期格式化为年月日，其他格式交由模板原样展示。
    const displayDay = (day) => /^\d{8}$/.test(day) ? `${day.slice(0, 4)}-${day.slice(4, 6)}-${day.slice(6)}` : day;
    return {
      state, connected, error, capitalEditing, capitalInput, positionInput, saving, connectionLabel,
      editCapital, saveCapital, editPosition, savePosition, removePosition, displayDay,
      exchanges, products, months, listedContracts, selectedContract, productsLoading, contractsLoading,
      productMessage, contractMessage, exchangeChanged, productChanged, loadProducts, loadContracts,
      // 按人民币格式显示金额，缺失时显示占位符。
      money: (value) => value == null ? "—" : currency.format(value),
      // 将浮盈相对本金的比率显示为百分比。
      percentage: (value) => value == null ? "—" : percent.format(value),
      // 用看板统一的小数精度显示行情数值。
      quoteNumber: (value) => value == null ? "—" : decimal.format(value),
      greekFields,
      // 显示总持仓杠杆率的倍数。
      leverageNumber: (value) => value == null ? "—" : `${leverage.format(value)} 倍`,
      // 按浮盈正负选择样式，零值和缺失值使用默认样式。
      pnlClass: (value) => Number(value) > 0 ? "gain" : Number(value) < 0 ? "loss" : "",
      // 组合报价日期与时刻，时刻缺失时仅显示日期。
      quoteDate: (quote) => quote ? [displayDay(quote.action_day), quote.time].filter(Boolean).join(" ") : "—",
    };
  },
}).mount("#dashboard");
