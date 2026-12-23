import {computed, createApp, onMounted, onUnmounted, reactive, ref} from "./vue.js";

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
const greekSummaryFields = [
    greekFields[0],
    {label: "平均 Delta", key: "average_delta", unit: "净 Delta ÷ 总手数"},
    ...greekFields.slice(1),
    {label: "净 Delta 敞口", key: "net_delta_exposure", unit: "标的价 × 持仓 Delta × 乘数"},
    {label: "被行权名义金额（元）", key: "assignment_notional", unit: "行权价 × 卖出手数 × 乘数"},
];
const optionTypes = {"1": "Call", "2": "Put"};
const percent = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 2 });
const statuses = {
  connecting: "连接中",
  connected: "已连接",
  disconnected: "行情已断开",
  error: "行情连接异常",
  subscription_error: "行情订阅失败",
};
const etfStatuses = {
  idle: "未订阅",
  connecting: "获取中",
  connected: "正常",
  partial: "部分缺价",
  no_quotes: "暂无报价",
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

function usePositionForm(request) {
    const draft = ref(null);
    const picker = computed(() => draft.value?.picker ?? null);
    let cachedExchanges = [];
    const emptyList = (items = []) => ({items, message: "", loading: false, refreshing: false});

    const months = computed(() => [...new Set(picker.value?.contracts.items.map((item) => item.month).filter(Boolean))]);
    const monthlyContracts = computed(() => {
        const selection = picker.value;
        return selection ? selection.contracts.items.filter((item) => item.month === selection.month) : [];
    });
    const availableOptionTypes = computed(() => [...new Set(monthlyContracts.value
        .map((item) => item.option_type).filter(Boolean))].sort());
    const optionContracts = computed(() => monthlyContracts.value.filter((item) => item.option_type === picker.value?.optionType));
    const strikes = computed(() => [...new Set(optionContracts.value.map((item) => item.strike).filter((strike) => strike != null))]
        .sort((left, right) => left - right));
    const matchingContracts = computed(() => {
        if (!availableOptionTypes.value.length) return monthlyContracts.value;
        const {strike, optionType} = picker.value;
        if (!optionType || !/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(strike.trim())) return [];
        return optionContracts.value.filter((item) => item.strike === Number(strike));
    });
    const selectedContract = computed(() => {
        if (!picker.value) return draft.value?.originalContract;
        const matches = matchingContracts.value;
        return matches.length === 1 ? matches[0] : matches.find((item) => item.instrument === picker.value.instrument);
    });
    const spotQuantity = computed(() => (picker.value ? picker.value.product : selectedContract.value?.product)?.endsWith("_spot"));
    const refreshing = computed(() => picker.value?.products.refreshing || picker.value?.contracts.refreshing);
    const canRefresh = computed(() => Boolean(picker.value?.exchange) && !picker.value.contracts.loading && !refreshing.value);

    function startLoad(key, {items = [], refreshing = false, loading = true} = {}) {
        const selection = picker.value;
        selection[key] = {...emptyList(items), loading, refreshing};
        const load = selection[key];
        // 选择器关闭后，或同一列表已有更新的请求时，旧响应失效。
        const current = () => picker.value === selection && selection[key] === load;
        return {load, current};
    }

    async function loadExchanges() {
        if (cachedExchanges.length) {
            picker.value.exchanges = emptyList(cachedExchanges);
            return;
        }
        const {load, current} = startLoad("exchanges");
        try {
            const items = await (await request("/api/contracts/exchanges", "GET")).json();
            if (!current()) return;
            cachedExchanges = items;
            load.items = items;
        } catch {
            if (current()) load.message = "无法加载交易所，请重新打开录入表单。";
        } finally {
            load.loading = false;
        }
    }

    async function loadProducts(refresh = false) {
        const selection = picker.value;
        if (!selection?.exchange) return;
        const query = new URLSearchParams({exchange: selection.exchange});
        const {load, current} = startLoad("products", {
            items: refresh ? selection.products.items : [], loading: !refresh, refreshing: refresh,
        });
        try {
            let message = "";
            if (refresh) {
                const result = await (await request(`/api/contracts/refresh?${query}`, "POST")).json();
                if (!current()) return;
                message = result.failed ? "合约同步失败，请重试。" : "合约已刷新。";
                load.items = [];
                load.loading = true;
            }
            const result = await (await request(`/api/contracts/products?${query}`, "GET")).json();
            if (!current()) return;
            load.items = result.items;
            load.message = message;
        } catch {
            if (current()) load.message = load.loading ? "无法加载品种，请重试。" : "合约同步失败，请重试。";
        } finally {
            load.loading = false;
            load.refreshing = false;
        }
    }

    async function loadContracts(refresh = false) {
        const {exchange, product, contracts} = picker.value;
        const {load, current} = startLoad("contracts", {
            items: contracts.items, loading: !contracts.items.length, refreshing: refresh,
        });
        try {
            const query = new URLSearchParams({exchange, product});
            let result = await (await request(`/api/contracts?${query}`, refresh ? "POST" : "GET")).json();
            if (!current()) return;
            load.items = result.items;
            if (result.refreshing) {
                load.loading = !result.items.length;
                load.message = "正在刷新合约…";
                query.set("wait", "true");
                result = await (await request(`/api/contracts?${query}`, "GET")).json();
                if (!current()) return;
                load.items = result.items;
                load.message = "";
            }
            if (result.unavailable || result.refresh_failed) {
                load.message = result.items.length ? "合约同步失败，当前显示本地资料。" : "合约同步失败，请重试。";
            } else if (!result.items.length) {
                load.message = "该品种没有可用的合约。";
            }
        } catch {
            if (current()) load.message = "无法加载合约，请重试。";
        } finally {
            load.loading = false;
            load.refreshing = false;
        }
    }

    function optionTypeChanged() {
        picker.value.strike = "";
        picker.value.instrument = "";
    }

    function monthChanged() {
        picker.value.optionType = "";
        optionTypeChanged();
    }

    function productChanged() {
        const selection = picker.value;
        selection.month = "";
        monthChanged();
        selection.contracts = emptyList();
        if (selection.products.refreshing) selection.products = emptyList(selection.products.items);
        selection.products.message = "";
        if (selection.product) return loadContracts();
    }

    function exchangeChanged() {
        const selection = picker.value;
        selection.product = "";
        selection.products = emptyList();
        productChanged();
        return loadProducts();
    }

    function refreshContracts() {
        if (!canRefresh.value) return;
        return picker.value.product ? loadContracts(true) : loadProducts(true);
    }

    function retryProducts() {
        return loadProducts();
    }

    async function reloadCatalog() {
        cachedExchanges = [];
        if (picker.value) await Promise.all([loadExchanges(), loadProducts()]);
    }

    function changeContract() {
        draft.value.picker = {
            exchange: "", product: "", month: "", optionType: "", strike: "", instrument: "",
            exchanges: emptyList(), products: emptyList(), contracts: emptyList(),
        };
        return loadExchanges();
    }

    function edit(position) {
        draft.value = {
            id: position?.id, originalContract: position, picker: null,
            quantity: position?.quantity ?? 1, side: position?.side ?? "long", entry_price: position?.entry_price ?? "",
        };
        if (!position) return changeContract();
    }

    function keepOriginalContract() {
        draft.value.picker = null;
    }

    function close() {
        draft.value = null;
    }

    return reactive({
        draft, picker, months, availableOptionTypes, strikes, matchingContracts, selectedContract, spotQuantity,
        refreshing, canRefresh,
        edit, close, changeContract, keepOriginalContract, exchangeChanged, productChanged, monthChanged,
        optionTypeChanged, refreshContracts, retryProducts, reloadCatalog,
    });
}

createApp({
  // 初始化看板状态、持仓录入草稿和模板需要的操作。
  setup() {
    const state = ref(null);
    const connected = ref(false);
    const error = ref("");
    const capitalEditing = ref(false);
    const capitalInput = ref("");
    const rateInput = ref("");
      const positionForm = usePositionForm(request);
      const metadataSyncing = ref(false);
      const metadataMessage = ref("");
    const saving = ref(false);
    let socket;
    let retry;
    let stopped = false;
    function feedLabel(feed) {
      if (feed.mode === "replay") return (feed.source || feed.market) + " 回放";
      return feed.source ? feed.market + " · " + feed.source : feed.market;
    }

    // 看板断开时优先提示；ETF 展示报价覆盖情况，其他市场沿用连接状态。
    function connectionLabel(feed) {
      if (!connected.value) return "等待看板更新";
      if (feed.market === "ETF 期权") return etfStatuses[feed.status] ?? "等待报价";
      const labels = feed.mode === "latest" ? snapshotStatuses : statuses;
      return labels[feed.status] ?? "等待报价";
    }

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
      rateInput.value = state.value.annual_rate_percent;
      capitalEditing.value = true;
    }

    // 保存手录本金。输入为空时提交 null 清除本金。
    function saveCapital() {
      return mutate(async () => {
        await request("/api/capital", "PUT", {
          capital: capitalInput.value === "" ? null : capitalInput.value,
          annual_rate_percent: rateInput.value,
        });
        capitalEditing.value = false;
      });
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
              await positionForm.reloadCatalog();
          } catch {
              metadataMessage.value = "基础资料同步失败，请重试。";
          } finally {
              metadataSyncing.value = false;
          }
      }

    function editPosition(position) {
      error.value = "";
        return positionForm.edit(position);
    }

    // 根据草稿是否有 ID 选择新增或更新接口，保存成功后关闭表单。
    function savePosition() {
        const {draft, selectedContract} = positionForm;
        if (!selectedContract) return;
        const {exchange, instrument} = selectedContract;
        const {id, side, quantity, entry_price} = draft;
      return mutate(async () => {
        await request(id ? `/api/positions/${id}` : "/api/positions", id ? "PUT" : "POST", {
          exchange, instrument, side, quantity, entry_price,
        });
          if (positionForm.draft === draft) positionForm.close();
      });
    }

    // 确认后移除持仓。若该持仓正在编辑，一并关闭对应表单。
    function removePosition(position) {
        const month = position.month ? `（${position.month}）` : "";
        if (!window.confirm(`移除 ${positionLabel(position)}${month}的这笔持仓？`)) return;
      return mutate(async () => {
        await request(`/api/positions/${position.id}`, "DELETE");
          if (positionForm.draft?.id === position.id) positionForm.close();
      });
    }

    // 将行情的八位日期格式化为年月日，其他格式交由模板原样展示。
    const displayDay = (day) => /^\d{8}$/.test(day) ? `${day.slice(0, 4)}-${day.slice(4, 6)}-${day.slice(6)}` : day;
    return {
        state, connected, error, capitalEditing, capitalInput, rateInput, positionForm, saving, feedLabel, connectionLabel,
        editCapital, saveCapital, editPosition, savePosition, removePosition, displayDay, positionLabel,
        metadataSyncing, metadataMessage, syncMetadata,
      // 按人民币格式显示金额，缺失时显示占位符。
      money: (value) => value == null ? "—" : currency.format(value),
      // 将浮盈相对本金的比率显示为百分比。
      percentage: (value) => value == null ? "—" : percent.format(value),
      // 用看板统一的小数精度显示行情数值。
      quoteNumber: (value) => value == null ? "—" : decimal.format(value),
        greekExposureNumber: (value, field) => {
            const number = Number(value);
            if (field === "net_delta_exposure") return currency.format(number);
            if (field !== "delta" && field !== "average_delta") {
                return Math.abs(number) < 0.5 ? "0" : integer.format(number);
            }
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
