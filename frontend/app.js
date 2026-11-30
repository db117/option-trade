import {computed, createApp, onMounted, onUnmounted, ref} from "./vue.js";

const currency = new Intl.NumberFormat("zh-CN", { style: "currency", currency: "CNY" });
const decimal = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 5 });
const integer = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 0});
const leverage = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2});
const greekFields = [
    {label: "Delta", key: "delta", unit: "按多空手数加总"},
    {label: "Gamma", key: "gamma", unit: "Delta 变化 / 报价单位"},
    {label: "Theta", key: "theta", unit: "元 / 日"},
    {label: "Vega", key: "vega", unit: "元 / 波动率百分点"},
];
const greekSummaryFields = [...greekFields, {label: "金额（元）", key: "strike_delta", unit: "行权价 × Delta × 乘数"}];
const optionTypes = {"1": "Call", "2": "Put"};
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

function positionLabel(position) {
    const name = position.product_name?.replace(/(?:看涨|看跌|股指)?期权$/, "")
        || position.underlying || position.name;
    const type = optionTypes[position.option_type];
    const strike = position.strike == null ? "" : decimal.format(position.strike);
    return [name, type, strike].filter(Boolean).join(" ");
}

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
      const contractRefreshing = ref(false);
      const metadataSyncing = ref(false);
      const metadataMessage = ref("");
    const saving = ref(false);
      let contractRequest = 0;
    let socket;
    let retry;
    let stopped = false;
    // 先判断看板连接是否可用，再按行情模式解释该路行情的状态。
    function connectionLabel(feed) {
      if (!connected.value) return "等待看板更新";
      const labels = feed.mode === "latest" ? snapshotStatuses : statuses;
      return labels[feed.status] ?? "等待报价";
    }

      const months = computed(() => [...new Set(contracts.value.map((item) => item.month).filter(Boolean))]);
      const monthlyContracts = computed(() => contracts.value.filter((item) => item.month === positionInput.value?.month));
      const availableOptionTypes = computed(() => [...new Set(monthlyContracts.value.map((item) => item.option_type).filter(Boolean))].sort());
      const optionContracts = computed(() => monthlyContracts.value.filter((item) => item.option_type === positionInput.value?.optionType));
      const strikes = computed(() => [...new Set(optionContracts.value.map((item) => item.strike).filter((strike) => strike != null))]
          .sort((left, right) => left - right));
      const matchingContracts = computed(() => {
          if (!availableOptionTypes.value.length) return monthlyContracts.value;
          const strike = positionInput.value.strike.trim();
          if (!/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(strike) || !positionInput.value.optionType) return [];
          return optionContracts.value.filter((item) => item.strike === Number(strike));
      });
      const selectedContract = computed(() => {
          const draft = positionInput.value;
          if (!draft?.contractPickerOpen) return draft?.originalContract;
          const matches = matchingContracts.value;
          return matches.length === 1 ? matches[0] : matches.find((item) => item.instrument === draft.instrument);
      });
      const spotQuantity = computed(() => (positionInput.value?.contractPickerOpen
          ? positionInput.value.product : selectedContract.value?.product)?.endsWith("_spot"));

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

      async function syncMetadata() {
          metadataSyncing.value = true;
          metadataMessage.value = "";
          try {
              const result = await (await request("/api/market-metadata/sync", "POST")).json();
              const names = {markets: "交易所", products: "品种", times: "交易时段"};
              metadataMessage.value = result.failed.length
                  ? `${result.failed.map(key => names[key]).join("、")}同步失败，继续使用本地资料。`
                  : "基础资料已同步。";
              exchanges.value = [];
              await loadExchanges();
              if (positionInput.value?.exchange) await loadProducts(positionInput.value);
          } catch {
              metadataMessage.value = "基础资料同步失败，请重试。";
          } finally {
              metadataSyncing.value = false;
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
      async function refreshContracts(draft) {
          const exchange = draft.exchange;
          contractRefreshing.value = true;
          try {
              if (draft.product) {
                  await loadContracts(draft, true);
              } else {
                  const query = new URLSearchParams({exchange});
                  const result = await (await request(`/api/contracts/refresh?${query}`, "POST")).json();
                  if (positionInput.value === draft && draft.exchange === exchange) {
                      await loadProducts(draft);
                      productMessage.value = result.failed ? "合约同步失败，请重试。" : "合约已刷新。";
                  }
              }
          } catch {
              if (positionInput.value === draft && draft.exchange === exchange) productMessage.value = "合约同步失败，请重试。";
          } finally {
              contractRefreshing.value = false;
          }
      }

      async function loadContracts(draft, reload = false) {
      const { exchange, product } = draft;
          const requestId = ++contractRequest;
          // 用户可能切走再选回同一品种，只接收当前选择的最新请求。
          const current = () => requestId === contractRequest && positionInput.value === draft
              && draft.exchange === exchange && draft.product === product;
      contractMessage.value = "";
          contractsLoading.value = !contracts.value.length;
      try {
        const query = new URLSearchParams({ exchange, product });
          let result = await (await request(`/api/contracts?${query}`, reload ? "POST" : "GET")).json();
          if (!current()) return;
          contracts.value = result.items;
          if (result.refreshing) {
              contractsLoading.value = !result.items.length;
              contractMessage.value = "正在刷新合约…";
              query.set("wait", "true");
              result = await (await request(`/api/contracts?${query}`, "GET")).json();
              if (!current()) return;
              contracts.value = result.items;
              contractMessage.value = "";
          }
          if (result.unavailable || result.refresh_failed) {
              contractMessage.value = result.items.length ? "合约同步失败，当前显示本地资料。"
                  : "合约同步失败，请重试。";
          } else if (!result.items.length) {
              contractMessage.value = "该品种没有可用的合约。";
          }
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
        monthChanged();
      contracts.value = [];
        productMessage.value = "";
      contractMessage.value = "";
      contractsLoading.value = false;
      if (draft.product) void loadContracts(draft);
    }

      function monthChanged() {
          positionInput.value.optionType = "";
          optionTypeChanged();
      }

      function optionTypeChanged() {
          positionInput.value.strike = "";
          positionInput.value.instrument = "";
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
        positionInput.value = {
            id: position?.id, originalContract: position, contractPickerOpen: !position,
            exchange: "", product: "", month: "", optionType: "", strike: "", instrument: "",
            quantity: position?.quantity ?? 1, side: position?.side ?? "long", entry_price: position?.entry_price ?? "",
        };
        if (!position) void loadExchanges();
    }

      function changeContract() {
          const draft = positionInput.value;
          draft.contractPickerOpen = true;
      void loadExchanges();
    }

    // 根据草稿是否有 ID 选择新增或更新接口，保存成功后关闭表单。
    function savePosition() {
        const contract = selectedContract.value;
        if (!contract) return;
        const {exchange, instrument} = contract;
        const {id, side, quantity, entry_price} = positionInput.value;
      return mutate(async () => {
        await request(id ? `/api/positions/${id}` : "/api/positions", id ? "PUT" : "POST", {
          exchange, instrument, side, quantity, entry_price,
        });
        positionInput.value = null;
      });
    }

    // 确认后移除持仓。若该持仓正在编辑，一并关闭对应表单。
    function removePosition(position) {
        const month = position.month ? `（${position.month}）` : "";
        if (!window.confirm(`移除 ${positionLabel(position)}${month}的这笔持仓？`)) return;
      return mutate(async () => {
        await request(`/api/positions/${position.id}`, "DELETE");
        if (positionInput.value?.id === position.id) positionInput.value = null;
      });
    }

    // 将行情的八位日期格式化为年月日，其他格式交由模板原样展示。
    const displayDay = (day) => /^\d{8}$/.test(day) ? `${day.slice(0, 4)}-${day.slice(4, 6)}-${day.slice(6)}` : day;
    return {
      state, connected, error, capitalEditing, capitalInput, positionInput, saving, connectionLabel,
        editCapital, saveCapital, editPosition, savePosition, removePosition, displayDay, positionLabel,
        exchanges, products, months, availableOptionTypes, strikes, matchingContracts, selectedContract, spotQuantity,
        productsLoading, contractsLoading, changeContract, monthChanged, optionTypeChanged,
        metadataSyncing, metadataMessage, syncMetadata, contractRefreshing, refreshContracts,
      productMessage, contractMessage, exchangeChanged, productChanged, loadProducts, loadContracts,
      // 按人民币格式显示金额，缺失时显示占位符。
      money: (value) => value == null ? "—" : currency.format(value),
      // 将浮盈相对本金的比率显示为百分比。
      percentage: (value) => value == null ? "—" : percent.format(value),
      // 用看板统一的小数精度显示行情数值。
      quoteNumber: (value) => value == null ? "—" : decimal.format(value),
        greekExposureNumber: (value, field) => {
            const number = Number(value);
            if (field !== "delta") return Math.abs(number) < 0.5 ? "0" : integer.format(number);
            return number !== 0 && Math.abs(number) < 0.00001
                ? number.toExponential(2)
                : decimal.format(number);
        },
        greekFields, greekSummaryFields,
      // 显示总持仓杠杆率的倍数。
      leverageNumber: (value) => value == null ? "—" : `${leverage.format(value)} 倍`,
      // 按浮盈正负选择样式，零值和缺失值使用默认样式。
      pnlClass: (value) => Number(value) > 0 ? "gain" : Number(value) < 0 ? "loss" : "",
      // 组合报价日期与时刻，时刻缺失时仅显示日期。
      quoteDate: (quote) => quote ? [displayDay(quote.action_day), quote.time].filter(Boolean).join(" ") : "—",
    };
  },
}).mount("#dashboard");
