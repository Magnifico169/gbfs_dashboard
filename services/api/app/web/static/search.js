"use strict";

function initializeSearch(field, source, label) {
  const chartStation = field.id === "chart-station";
  if (chartStation) {
    // The browser can select the last inserted option during a live HTML swap.
    field.value = field.querySelector("option[selected]")?.value ?? "";
  }
  if (field.hidden && chartStation) field.dispatchEvent(new Event("refresh-options"));
  if (field.hidden || field.disabled || !source) return;
  const freeSearch = field.matches("input");
  const wrapper = document.createElement("span");
  wrapper.className = "search-picker";
  const input = document.createElement("input");
  input.type = "text";
  input.autocomplete = "off";
  input.placeholder = freeSearch ? field.placeholder : "Введите название или ID";
  input.dataset.searchFor = field.name;
  if (field.hasAttribute("form")) input.setAttribute("form", field.getAttribute("form"));
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-label", label);
  input.setAttribute("aria-autocomplete", "list");
  const list = document.createElement("span");
  list.id = "suggestions-" + field.name;
  list.className = "search-options";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", label);
  input.setAttribute("aria-controls", list.id);
  if (field.id) {
    input.id = field.id + "-search";
    for (const associated of Array.from(field.labels)) {
      if (associated.htmlFor === field.id) associated.htmlFor = input.id;
    }
  }
  field.before(wrapper);
  wrapper.append(input, list);
  field.hidden = true;

  let active = -1;
  let choices = [];
  const optionName = (option) => option?.dataset.name || option?.text || "";
  function close() {
    input.readOnly = !freeSearch || field.dataset.selectedLabel !== undefined;
    input.value = freeSearch
      ? field.dataset.selectedLabel ?? field.value
      : optionName(field.selectedOptions[0]);
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    list.hidden = true;
    list.replaceChildren();
    active = -1;
  }
  function show(query) {
    const term = query.trim().toLocaleLowerCase();
    choices = Array.from(source.options).filter((option) => {
      if (option.disabled) return false;
      if (freeSearch && !option.value) return false;
      const text = [option.text, option.value, option.dataset.address || ""].join(" ");
      return text.toLocaleLowerCase().includes(term);
    });
    active = -1;
    input.removeAttribute("aria-activedescendant");
    list.replaceChildren();
    choices.forEach((choice, index) => {
      const row = document.createElement("span");
      row.id = list.id + "-" + index;
      row.setAttribute("role", "option");
      row.dataset.index = index;
      row.textContent = optionName(choice);
      if (chartStation || choice.dataset.count) {
        row.setAttribute("aria-current", String(choice.selected));
        if (choice.dataset.count) {
          const count = document.createElement("strong");
          count.textContent = choice.dataset.count;
          row.append(count);
        }
      }
      list.append(row);
    });
    if (!choices.length) list.textContent = "Совпадений нет";
    list.hidden = false;
    input.setAttribute("aria-expanded", "true");
  }
  function open() {
    if (!list.hidden || field.disabled) return;
    const selected = input.readOnly;
    input.readOnly = false;
    if (selected) {
      if (freeSearch) input.select();
      else input.value = "";
    }
    show(selected ? "" : input.value);
  }
  function choose(index) {
    const option = choices[index];
    field.value = option.value;
    if (freeSearch) field.dataset.selectedLabel = optionName(option);
    close();
    field.dispatchEvent(new Event(freeSearch ? "input" : "change", { bubbles: true }));
  }
  input.addEventListener("click", open);
  wrapper.addEventListener("focusout", (event) => {
    if (!wrapper.contains(event.relatedTarget)) close();
  });
  input.addEventListener("input", () => {
    if (freeSearch) {
      delete field.dataset.selectedLabel;
      field.value = input.value;
      field.dispatchEvent(new Event("input", { bubbles: true }));
    }
    show(input.value);
  });
  input.addEventListener("change", (event) => event.stopPropagation());
  list.addEventListener("mousedown", (event) => event.preventDefault());
  list.addEventListener("click", (event) => {
    const row = event.target.closest("[data-index]");
    event.preventDefault();
    if (row) choose(Number(row.dataset.index));
  });
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !list.hidden) {
      event.preventDefault();
      close();
    } else if (["ArrowDown", "ArrowUp"].includes(event.key)) {
      event.preventDefault();
      open();
      if (!choices.length) return;
      if (active >= 0) list.children[active].setAttribute("aria-selected", "false");
      const last = choices.length - 1;
      if (event.key === "ArrowDown") active = Math.min(active + 1, last);
      else active = active < 0 ? last : Math.max(active - 1, 0);
      const row = list.children[active];
      row.setAttribute("aria-selected", "true");
      input.setAttribute("aria-activedescendant", row.id);
      row.scrollIntoView({ block: "nearest" });
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (list.hidden) open();
      else if (active >= 0 || choices.length === 1) choose(Math.max(0, active));
      else close();
    }
  });
  if (!freeSearch) {
    field.addEventListener("refresh-options", () => {
      const scroll = list.scrollTop;
      const activeId = choices[active]?.value;
      if (list.hidden) {
        close();
        return;
      }
      show(input.value);
      active = choices.findIndex((choice) => choice.value === activeId);
      if (active >= 0) {
        list.children[active].setAttribute("aria-selected", "true");
        input.setAttribute("aria-activedescendant", list.children[active].id);
      }
      list.scrollTop = scroll;
    });
  }
  field.addEventListener("invalid", (event) => {
    event.preventDefault();
    input.focus();
    open();
  });
  close();
}
