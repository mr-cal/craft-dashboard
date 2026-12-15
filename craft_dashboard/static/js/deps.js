// Dependency usage: one 25/75 section per application, rows are branches
// (main first, then hotfix branches newest-first) and columns are craft
// libraries — the transpose of the old all-apps matrix, which grew one
// column per hotfix branch. Data comes from /stats/dependencies/data.

const div = document.getElementById("libs-and-apps-table");
if (!div) throw new Error("No #libs-and-apps-table div found");

/** Replace the table area with an accessible, retryable error message. */
function renderError(message) {
  div.replaceChildren();
  const notification = document.createElement("div");
  notification.className = "p-notification--negative";
  notification.setAttribute("role", "alert");

  const content = document.createElement("div");
  content.className = "p-notification__content";

  const title = document.createElement("h5");
  title.className = "p-notification__title";
  title.textContent = "Unable to load dependencies";

  const text = document.createElement("p");
  text.className = "p-notification__message";
  text.textContent = message + " Reload the page to try again.";

  content.append(title, text);
  notification.appendChild(content);
  div.appendChild(notification);
}

/** "hotfix/8.2.1" → [8, 2, 1]; non-numeric parts count as 0. */
function versionTuple(branch) {
  return branch
    .replace(/^hotfix\//, "")
    .split(".")
    .map((part) => parseInt(part, 10) || 0);
}

/** Element-wise tuple comparison, missing positions treated as 0. */
function compareTuples(a, b) {
  const length = Math.max(a.length, b.length);
  for (let i = 0; i < length; i++) {
    const diff = (a[i] ?? 0) - (b[i] ?? 0);
    if (diff !== 0) return diff;
  }
  return 0;
}

/** main first, then hotfix branches newest-first. */
function compareBranches(a, b) {
  if (a === "main") return b === "main" ? 0 : -1;
  if (b === "main") return 1;
  return compareTuples(versionTuple(b), versionTuple(a));
}

function buildBranchTable(branches, libs, apps) {
  const table = document.createElement("table");

  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  const branchHeader = document.createElement("th");
  branchHeader.textContent = "Branch";
  headRow.appendChild(branchHeader);
  for (const lib of libs) {
    const th = document.createElement("th");
    th.textContent = lib;
    th.className = "u-align--right";
    headRow.appendChild(th);
  }
  thead.appendChild(headRow);
  table.appendChild(thead);

  const tbody = document.createElement("tbody");
  for (const { key, branch } of branches) {
    const tr = document.createElement("tr");
    const branchCell = document.createElement("td");
    branchCell.textContent = branch;
    tr.appendChild(branchCell);

    for (const lib of libs) {
      const td = document.createElement("td");
      td.className = "u-align--right";
      const depInfo = apps[key]?.[lib];
      if (depInfo) {
        if (depInfo.version !== undefined) {
          if (depInfo.outdated) {
            td.classList.add("outdated");
            td.appendChild(document.createTextNode(depInfo.version));
            td.appendChild(document.createElement("br"));
            const latest = document.createElement("small");
            latest.textContent = "(" + depInfo.latest + ")";
            td.appendChild(latest);
          } else {
            td.textContent = depInfo.version;
          }
        } else {
          // Fallback: show version_spec for projects without uv.lock data
          td.textContent = depInfo.version_spec;
        }
      } else {
        td.textContent = "—";
        td.classList.add("not-used");
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  return table;
}

function renderSections(deps) {
  // Group app/branch keys by application name.
  // e.g. "charmcraft/hotfix/3.5" → appGroups["charmcraft"] = [{key, branch: "hotfix/3.5"}, ...]
  const appGroups = {};
  for (const key of Object.keys(deps.apps)) {
    const slash = key.indexOf("/");
    const appName = slash === -1 ? key : key.slice(0, slash);
    const branch = slash === -1 ? "main" : key.slice(slash + 1);
    if (!appGroups[appName]) appGroups[appName] = [];
    appGroups[appName].push({ key, branch });
  }

  const children = [];
  for (const [appIndex, appName] of Object.keys(appGroups).sort().entries()) {
    if (appIndex > 0) {
      const ruleRow = document.createElement("div");
      ruleRow.className = "row";
      const rule = document.createElement("hr");
      rule.className = "p-rule";
      ruleRow.appendChild(rule);
      children.push(ruleRow);
    }

    const branches = appGroups[appName].sort((a, b) =>
      compareBranches(a.branch, b.branch)
    );

    const section = document.createElement("div");
    section.className = "row--25-75";

    const aside = document.createElement("div");
    aside.className = "col";
    const heading = document.createElement("h3");
    const link = document.createElement("a");
    link.href = "https://github.com/canonical/" + appName;
    link.textContent = appName;
    link.target = "_blank";
    link.rel = "noopener";
    heading.appendChild(link);
    aside.appendChild(heading);

    const main = document.createElement("div");
    main.className = "col";
    const container = document.createElement("div");
    container.className = "u-table-container";
    container.appendChild(buildBranchTable(branches, deps.libs, deps.apps));
    main.appendChild(container);

    section.append(aside, main);
    children.push(section);
  }

  div.replaceChildren(...children);
}

try {
  const response = await fetch("/stats/dependencies/data");
  if (!response.ok) {
    renderError(`The server returned ${response.status} ${response.statusText}.`);
  } else {
    renderSections(await response.json());
  }
} catch (error) {
  console.error("Failed to load dependency data", error);
  renderError("The request failed, which usually means a network problem.");
}
