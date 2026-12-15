// Shared Chart.js helpers used by both the Stats/Trends page (trends.js)
// and the Engagement/Forums page (engagement.js), to avoid duplicating
// theme handling, checkbox rendering, and rolling-average math.

import { chartDataTablePlugin } from "/static/js/chart-a11y.js";

export const CHART_COLORS = {
  // Ubuntu palette hues, lightened where the original fails contrast on the
  // dark card surface (#1b1f27/#202020): the darkest entries (#333333,
  // #772953, #5E2750, #77216F, #335280) measured 1.3–2.3:1 against it.
  palette: [
    "#E95420", "#0E8420", "#0066CC", "#772953", "#AEA79F",
    "#333333", "#007AA6", "#C7162B", "#F99B11", "#38B44A",
    "#5E2750", "#77216F", "#335280",
  ],
  darkPalette: [
    "#E95420", "#6DDF8D", "#5B95F2", "#D8B4FE", "#AEA79F",
    "#C7C7C7", "#4FB3D9", "#FF6B7A", "#F99B11", "#38B44A",
    "#C79FD6", "#C084D8", "#8AB4F8",
  ],
};

export function getThemeColors(rootElement = document.documentElement) {
  const themeName = rootElement.dataset.theme;
  const isDarkReader =
    rootElement.getAttribute("data-darkreader-scheme") === "dark" ||
    rootElement.hasAttribute("data-darkreader-mode");
  const isDark =
    document.documentElement.classList.contains("is-dark") ||
    themeName === "dark" ||
    isDarkReader;
  const textColor = isDark ? "#f3f3f3" : "#111";
  const gridColor = isDark ? "#4b5563" : "#e5e5e5";
  const palette = isDark ? CHART_COLORS.darkPalette : CHART_COLORS.palette;
  return { isDark, textColor, gridColor, palette };
}

// Map a dataset color to its counterpart in the other theme's palette, so a
// theme switch recolors existing datasets without knowing which page built
// them. Colors may carry an alpha suffix ("#rrggbb20") from the call sites.
function themedColor(color, isDark) {
  if (typeof color !== "string") {
    return color;
  }
  const base = color.slice(0, 7);
  const suffix = color.slice(7);
  const lightIndex = CHART_COLORS.palette.indexOf(base);
  if (lightIndex >= 0) {
    const themed = isDark
      ? CHART_COLORS.darkPalette[lightIndex]
      : CHART_COLORS.palette[lightIndex];
    return themed + suffix;
  }
  const darkIndex = CHART_COLORS.darkPalette.indexOf(base);
  if (darkIndex >= 0) {
    const themed = isDark
      ? CHART_COLORS.darkPalette[darkIndex]
      : CHART_COLORS.palette[darkIndex];
    return themed + suffix;
  }
  return color;
}

// Creates a small "chart registry" object bound to a single page's
// document.documentElement, holding the list of registered charts and
// providing theme-aware helpers that operate on them.
Chart.register(chartDataTablePlugin);

export function createChartRegistry(rootElement) {
  const registeredCharts = [];

  function applyChartDefaults() {
    const { textColor, gridColor, palette } = getThemeColors(rootElement);
    Chart.defaults.color = textColor;
    Chart.defaults.borderColor = gridColor;
    return { textColor, gridColor, palette };
  }

  function applyScaleTheme(scales, themeColors) {
    Object.values(scales || {}).forEach((scale) => {
      if (!scale) {
        return;
      }
      scale.grid = { ...(scale.grid || {}), color: themeColors.gridColor };
      scale.border = { ...(scale.border || {}), color: themeColors.gridColor };
      scale.ticks = { ...(scale.ticks || {}), color: themeColors.textColor };
      if (scale.title) {
        scale.title = { ...scale.title, color: themeColors.textColor };
      }
    });
  }

  function applyChartTheme(chart) {
    const themeColors = applyChartDefaults();
    applyScaleTheme(chart.options.scales, themeColors);

    chart.data.datasets.forEach((dataset) => {
      if (dataset.borderColor) {
        dataset.borderColor = themedColor(dataset.borderColor, themeColors.isDark);
      }
      if (dataset.backgroundColor) {
        dataset.backgroundColor = themedColor(
          dataset.backgroundColor,
          themeColors.isDark
        );
      }
    });

    if (chart.options.plugins?.legend?.labels) {
      chart.options.plugins.legend.labels.color = themeColors.textColor;
    }

    if (chart.options.plugins?.tooltip) {
      chart.options.plugins.tooltip.titleColor = themeColors.textColor;
      chart.options.plugins.tooltip.bodyColor = themeColors.textColor;
      chart.options.plugins.tooltip.borderColor = themeColors.gridColor;
      chart.options.plugins.tooltip.backgroundColor = themeColors.isDark ? "#111827" : "#ffffff";
    }
  }

  function registerChart(chart) {
    applyChartTheme(chart);
    registeredCharts.push(chart);
    return chart;
  }

  function createLineChart(canvasId, yLabel, xLabel = "Date") {
    const themeColors = applyChartDefaults();
    return registerChart(new Chart(document.getElementById(canvasId), {
      type: "line",
      data: { labels: [], datasets: [] },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        elements: { point: { radius: 0 } },
        plugins: {
          legend: { display: false },
          tooltip: {
            mode: "index",
            intersect: false,
            titleColor: themeColors.textColor,
            bodyColor: themeColors.textColor,
            borderColor: themeColors.gridColor,
            backgroundColor: themeColors.isDark ? "#111827" : "#ffffff",
            callbacks: {
              label: function (context) {
                const val = context.parsed.y;
                const rounded = val === null ? null : Math.round(val);
                return `${context.dataset.label}: ${rounded}`;
              },
            },
          },
        },
        scales: {
          x: {
            display: true,
            title: { display: true, text: xLabel, color: themeColors.textColor },
            ticks: { color: themeColors.textColor },
            grid: { color: themeColors.gridColor },
            border: { color: themeColors.gridColor },
          },
          y: {
            display: true,
            beginAtZero: true,
            title: { display: true, text: yLabel, color: themeColors.textColor },
            ticks: { precision: 0, color: themeColors.textColor },
            grid: { color: themeColors.gridColor },
            border: { color: themeColors.gridColor },
          },
        },
        interaction: { mode: "nearest", axis: "x", intersect: false },
      },
    }));
  }

  function createBarChart(canvasId, xLabel) {
    const ctx = document.getElementById(canvasId);
    const themeColors = applyChartDefaults();

    // Wrap canvas in a positioned div (like starcraft-stats)
    const wrapper = document.createElement("div");
    wrapper.style.position = "relative";
    wrapper.style.height = `${CHART_BASE_HEIGHT_PX}px`;
    ctx.parentNode.insertBefore(wrapper, ctx);
    wrapper.appendChild(ctx);

    const chart = registerChart(new Chart(ctx, {
      type: "bar",
      data: { labels: [], datasets: [] },
      options: {
        indexAxis: "y",
        responsive: true,
        maintainAspectRatio: false,
        plugins: {
          legend: {
            display: true,
            position: "bottom",
            labels: { color: themeColors.textColor },
          },
          tooltip: {
            mode: "index",
            intersect: false,
            titleColor: themeColors.textColor,
            bodyColor: themeColors.textColor,
            borderColor: themeColors.gridColor,
            backgroundColor: themeColors.isDark ? "#111827" : "#ffffff",
          },
        },
        scales: {
          x: {
            display: true,
            beginAtZero: true,
            title: { display: true, text: xLabel, color: themeColors.textColor },
            ticks: { precision: 0, color: themeColors.textColor },
            grid: { color: themeColors.gridColor },
            border: { color: themeColors.gridColor },
          },
          y: {
            display: true,
            ticks: { color: themeColors.textColor },
            grid: { color: themeColors.gridColor },
            border: { color: themeColors.gridColor },
          },
        },
      },
    }));

    return { chart, wrapper };
  }

  function watchTheme() {
    const observedAttrs = [
      "class",
      "data-theme",
      "data-darkreader-scheme",
      "data-darkreader-mode",
    ];
    const themeObserver = new MutationObserver((mutations) => {
      if (!mutations.some((m) => observedAttrs.includes(m.attributeName))) {
        return;
      }
      registeredCharts.forEach((chart) => {
        applyChartTheme(chart);
        chart.update("none");
      });
    });
    themeObserver.observe(rootElement, {
      attributes: true,
      attributeFilter: observedAttrs,
    });
    return themeObserver;
  }

  function setTooltipsEnabled(enabled) {
    registeredCharts.forEach((chart) => {
      chart.options.plugins.tooltip.enabled = enabled;
      chart.update("none");
    });
  }

  function wireTooltipToggle(checkboxId) {
    const checkbox = document.getElementById(checkboxId);
    if (!checkbox) {
      return;
    }
    checkbox.addEventListener("change", (e) => {
      setTooltipsEnabled(!e.target.checked);
    });
  }

  return {
    registeredCharts,
    applyChartDefaults,
    applyScaleTheme,
    applyChartTheme,
    registerChart,
    createLineChart,
    createBarChart,
    watchTheme,
    setTooltipsEnabled,
    wireTooltipToggle,
  };
}

export const BAR_HEIGHT_PX = 28;
export const CHART_BASE_HEIGHT_PX = 80;

export function chartHeight(numBars, numDatasets) {
  return Math.max(1, numBars) * Math.max(1, numDatasets) * BAR_HEIGHT_PX + CHART_BASE_HEIGHT_PX;
}

export function createCheckboxItem(container, { id, label, checked, onChange, color }) {
  const labelEl = document.createElement("label");
  labelEl.style.cssText = "display:flex;align-items:center;gap:0.4rem;cursor:pointer;margin-bottom:0.3rem;";
  const cb = document.createElement("input");
  cb.type = "checkbox";
  cb.id = id;
  cb.checked = checked;
  cb.addEventListener("change", () => onChange(cb.checked));
  labelEl.appendChild(cb);
  if (color) {
    const swatch = document.createElement("span");
    swatch.style.cssText = "display:inline-block;width:12px;height:12px;flex-shrink:0;background:" + color + ";border:1px solid currentColor;";
    labelEl.appendChild(swatch);
  }
  labelEl.appendChild(document.createTextNode(label));
  container.appendChild(labelEl);
}

// Simple trailing rolling average over a fixed number of array positions.
// Treats null as excluded from the window, but 0 as included.
export function rollingAverage(data, windowSize) {
  const result = [];
  for (let i = 0; i < data.length; i++) {
    const start = Math.max(0, i - windowSize + 1);
    const window = data.slice(start, i + 1).filter((v) => v !== null);
    if (window.length === 0) {
      result.push(null);
    } else {
      result.push(window.reduce((sum, val) => sum + val, 0) / window.length);
    }
  }
  return result;
}

// Like rollingAverage but treats null/zero values as missing (skips them).
// Returns null when all values in the window are null/zero, so Chart.js can
// span across gaps with spanGaps: true instead of dropping to zero.
export function rollingAverageNullable(data, windowSize) {
  const result = [];
  for (let i = 0; i < data.length; i++) {
    const start = Math.max(0, i - windowSize + 1);
    const window = data.slice(start, i + 1).filter((v) => v !== null && v !== 0);
    if (window.length === 0) {
      result.push(null);
    } else {
      result.push(window.reduce((sum, val) => sum + val, 0) / window.length);
    }
  }
  return result;
}

// Wires up a "Date Range" filter group (matching stats/trends.html's
// #date-start/#date-end/#btn-date-apply/#btn-date-reset markup) to a
// caller-supplied onApply(startDate, endDate) callback, and returns a
// resetToDefault(defaultStartStr) helper.
export function wireDateRangeFilter({ onApply, onReset }) {
  const startInput = document.getElementById("date-start");
  const endInput = document.getElementById("date-end");
  const applyBtn = document.getElementById("btn-date-apply");
  const resetBtn = document.getElementById("btn-date-reset");

  function applyDateFilter() {
    const startStr = startInput.value;
    const endStr = endInput.value;

    if (!startStr || !endStr) {
      alert("Please select both start and end dates");
      return;
    }

    const startDate = new Date(startStr);
    const endDate = new Date(endStr);

    if (startDate > endDate) {
      alert("Start date must be before end date");
      return;
    }

    onApply(startDate, endDate);
  }

  function resetDateFilter(defaultStartStr) {
    const today = new Date().toISOString().slice(0, 10);
    startInput.value = defaultStartStr;
    endInput.value = today;
    if (onReset) {
      onReset();
    } else {
      applyDateFilter();
    }
  }

  if (applyBtn) {
    applyBtn.addEventListener("click", applyDateFilter);
  }
  if (resetBtn) {
    resetBtn.addEventListener("click", () => resetDateFilter(startInput?.dataset?.defaultStart || "2021-01-01"));
  }

  return { applyDateFilter, resetDateFilter };
}
