document.addEventListener("DOMContentLoaded", () => {
  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const providerPresets = JSON.parse(document.querySelector("#provider-presets")?.textContent || "{}");
  const presetsForType = type => providerPresets[type === "gmail" ? "imap" : type] || [];
  const refreshProviderPreset = (picker, type) => {
    if (!picker) return 0;
    const previous = picker.dataset.presetType === type ? picker.value : "";
    const presets = presetsForType(type);
    picker.dataset.presetType = type;
    picker.replaceChildren();
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "Fill in settings for…";
    picker.append(placeholder);
    let groupName = null;
    let group = null;
    const groupCounts = new Map();
    for (const preset of presets) {
      groupCounts.set(preset.group, (groupCounts.get(preset.group) || 0) + 1);
    }
    for (const preset of presets) {
      const grouped = groupCounts.get(preset.group) >= 2;
      if (grouped && preset.group !== groupName) {
        groupName = preset.group;
        group = document.createElement("optgroup");
        group.label = groupName;
        picker.append(group);
      } else if (!grouped) {
        groupName = null;
        group = null;
      }
      const option = document.createElement("option");
      option.value = preset.id;
      option.textContent = preset.label;
      if (grouped) group.append(option);
      else picker.append(option);
    }
    const field = picker.closest("[data-provider-preset-field]");
    picker.hidden = !presets.length;
    if (field) field.hidden = !presets.length;
    picker.value = presets.some(preset => preset.id === previous) ? previous : "";
    const hint = field?.querySelector("[data-provider-preset-hint]");
    const selected = presets.find(preset => preset.id === picker.value);
    if (hint) {
      hint.textContent = selected?.hint || "";
      hint.hidden = !selected?.hint;
    }
    return presets.length;
  };
  const applyProviderPreset = (picker, form, prefix = "") => {
    const accountType = form.querySelector('[name="type"]');
    const endpointType = form.querySelector(`[name="${prefix}_type"]`);
    const type = accountType ? accountType.value : endpointType?.value;
    const preset = presetsForType(type).find(item => item.id === picker.value);
    if (!preset) return;
    for (const [suffix, value] of Object.entries(preset.fields)) {
      const name = prefix ? `${prefix}_${suffix}` : suffix;
      const field = form.querySelector(`[name="${name}"]`);
      if (!field) continue;
      if (field.type === "checkbox") field.checked = Boolean(value);
      else field.value = value;
    }
    if (prefix === "mail_source") {
      const protonLayout = form.querySelector('[name="proton_bridge_layout"]');
      if (protonLayout?.type === "checkbox") {
        protonLayout.checked = Boolean(preset.options?.proton_bridge_layout);
      }
    }
  };
  const refresh = async (element) => {
    try {
      const response = await fetch(element.dataset.pollUrl, {headers: {"X-Requested-With": "fetch"}});
      if (response.ok) element.innerHTML = await response.text();
    } catch (_) {
      // A later poll will recover from temporary network failures.
    }
  };

  const list = document.querySelector("#job-list");
  if (list) setInterval(() => {
    fetch("/jobs/fragment").then(r => r.ok ? r.text() : null).then(html => {
      if (html !== null) list.innerHTML = html;
    }).catch(() => {});
  }, 2000);

  const detail = document.querySelector("#job-content");
  if (detail) setInterval(() => refresh(detail), 2000);

  document.addEventListener("submit", event => {
    const form = event.target.closest("form[data-confirm]");
    if (form && !window.confirm(form.dataset.confirm)) event.preventDefault();
  });

  document.addEventListener("click", event => {
    for (const menu of document.querySelectorAll("details.menu[open]")) {
      if (!menu.contains(event.target)) menu.open = false;
    }
  });

  const accountType = document.querySelector('form.form-stack select[name="type"]');
  if (accountType) {
    const form = accountType.form;
    const appCredential = form.querySelector('[name="app_credential"]');
    const certificateAction = form.querySelector('[name="app_certificate_action"]');
    const authMethodSelect = form.querySelector('[name="auth_method"]');
    const adminSelect = form.querySelector('[name="admin_mode"]');
    const providerPreset = form.querySelector("[data-provider-preset]");
    const updateAccountForm = () => {
      const type = accountType.value;
      refreshProviderPreset(providerPreset, type);
      const isWorkspace = type === "google_workspace";
      const isMicrosoftApp = type === "microsoft_app";
      const isGoogle = type === "google";
      const isMicrosoft = type === "microsoft";
      const isEws = type === "ews";
      const presetOAuth = isGoogle || isMicrosoft;
      if (presetOAuth && authMethodSelect) authMethodSelect.value = "oauth";
      const tokenOption = authMethodSelect?.querySelector('option[value="token"]');
      if (tokenOption) tokenOption.hidden = type === "imap";
      if (type === "imap" && authMethodSelect?.value === "token") authMethodSelect.value = "password";
      const authMethod = isEws ? "password" : authMethodSelect?.value || "password";
      for (const option of adminSelect?.querySelectorAll("[data-admin-mode]") || []) {
        option.hidden =
          (["ews_impersonation", "ews_delegate"].includes(option.value) && !isEws) ||
          Boolean(option.value && authMethod !== "password");
      }
      if (adminSelect?.selectedOptions[0]?.hidden) adminSelect.value = "";
      const adminMode = adminSelect?.value || "";
      const showField = (name, visible) => {
        const field = form.querySelector(`[name="${name}"]`)?.closest(".field, .check-field");
        if (field) field.hidden = !visible;
      };
      showField("tenant", isMicrosoft || isMicrosoftApp);
      const genericType = ["jmap", "imap", "carddav", "caldav"].includes(type);
      showField("url", genericType || isEws);
      showField("host", genericType);
      showField("port", genericType);
      showField("security", genericType);
      const urlInput = form.querySelector('[name="url"]');
      const urlOptionalSuffix = urlInput?.closest(".field")?.querySelector("[data-optional-suffix]");
      if (urlOptionalSuffix) urlOptionalSuffix.hidden = type !== "imap";
      const hostOptionalSuffix = form.querySelector('[name="host"]')
        ?.closest(".field")?.querySelector("[data-optional-suffix]");
      if (hostOptionalSuffix) hostOptionalSuffix.hidden = !["jmap", "carddav", "caldav"].includes(type);
      if (urlInput) {
        const urlExamples = {
          jmap: "https://mail.example.com",
          imap: "https://mail.example.com",
          carddav: "https://mail.example.com/dav/card/",
          caldav: "https://mail.example.com/dav/cal/",
          ews: "https://mail.example.com/EWS/Exchange.asmx"
        };
        urlInput.placeholder = urlExamples[type] || "https://mail.example.com";
      }
      showField("username", ["jmap", "imap", "carddav", "caldav", "ews", "microsoft"].includes(type));
      showField("auth_method", ["jmap", "imap", "carddav", "caldav"].includes(type));
      showField("admin_mode", ["jmap", "imap", "carddav", "caldav", "ews"].includes(type));
      showField("master_separator", adminMode === "master");
      showField("password", authMethod === "password" && ["jmap", "imap", "carddav", "caldav", "ews"].includes(type));
      showField("token", authMethod === "token" && ["jmap", "carddav", "caldav"].includes(type));
      showField("client_id", authMethod === "oauth" && !["ews", "google_workspace", "microsoft_app"].includes(type));
      showField("insecure_tls", ["jmap", "imap", "carddav", "caldav", "ews"].includes(type));
      const oauthSettings = form.querySelector("[data-account-oauth-settings]");
      const oauthEnabled = authMethod === "oauth" && !["ews", "google_workspace", "microsoft_app"].includes(type);
      if (oauthSettings) oauthSettings.hidden = !oauthEnabled;
      const issuerField = form.querySelector("[data-oauth-issuer-field]");
      if (issuerField) issuerField.hidden = !oauthEnabled || presetOAuth;
      const clientSecretField = form.querySelector("[data-oauth-client-secret]");
      const microsoftSecretSaved = clientSecretField?.querySelector("input")
        ?.dataset.microsoftSecretSaved === "1";
      if (clientSecretField) {
        clientSecretField.hidden = !oauthEnabled || (isMicrosoft && !microsoftSecretSaved);
      }
      const ewsAuthField = form.querySelector("[data-ews-auth-field]");
      if (ewsAuthField) ewsAuthField.hidden = !isEws;
      const appClientId = form.querySelector('[name="app_client_id"]');
      const appClientSecret = form.querySelector('[name="app_client_secret"]');
      if (appClientId) appClientId.closest(".field").hidden = !isMicrosoftApp;
      const certificateMode = appCredential?.value === "certificate";
      if (appClientSecret) {
        appClientSecret.closest(".field").hidden = !isMicrosoftApp || certificateMode;
      }
      const credentialField = form.querySelector("[data-microsoft-app-field] select[name='app_credential']")
        ?.closest(".field");
      if (credentialField) credentialField.hidden = !isMicrosoftApp;
      const certificateActionField = form.querySelector("[data-app-certificate-action-field]");
      if (certificateActionField) certificateActionField.hidden = !isMicrosoftApp || !certificateMode;
      const certificateYearsField = form.querySelector("[data-app-certificate-years-field]");
      if (certificateYearsField) {
        certificateYearsField.hidden = !isMicrosoftApp || !certificateMode || certificateAction?.value !== "generate";
      }
      for (const field of form.querySelectorAll("[data-app-certificate-upload-field]")) {
        field.hidden = !isMicrosoftApp || !certificateMode || certificateAction?.value !== "upload";
      }
      const secretHelp = form.querySelector("[data-app-secret-help]");
      if (secretHelp) secretHelp.hidden = certificateMode;
      const certificateHelp = form.querySelector("[data-app-certificate-help]");
      if (certificateHelp) certificateHelp.hidden = !certificateMode;
      const keyField = form.querySelector("[data-service-account-key-field]");
      if (keyField) keyField.hidden = !isWorkspace;
      const adminHelp = form.querySelector("[data-admin-help]");
      if (adminHelp) adminHelp.hidden = !adminMode || isEws;
      const googleOAuthHelp = form.querySelector("[data-google-oauth-help]");
      if (googleOAuthHelp) googleOAuthHelp.hidden = !isGoogle;
      const microsoftOAuthHelp = form.querySelector("[data-microsoft-oauth-help]");
      if (microsoftOAuthHelp) microsoftOAuthHelp.hidden = !isMicrosoft;
      const ewsAdminHelp = form.querySelector("[data-ews-admin-help]");
      if (ewsAdminHelp) ewsAdminHelp.hidden = !isEws;
      const workspaceHelp = form.querySelector("[data-google-workspace-help]");
      if (workspaceHelp) workspaceHelp.hidden = !isWorkspace;
      const microsoftAppHelp = form.querySelector("[data-microsoft-app-help]");
      if (microsoftAppHelp) microsoftAppHelp.hidden = !isMicrosoftApp;
      const oauthPanel = form.parentElement.querySelector("[data-account-oauth-panel]");
      if (oauthPanel) oauthPanel.hidden = !oauthEnabled;
    };
    accountType.addEventListener("change", updateAccountForm);
    authMethodSelect?.addEventListener("change", updateAccountForm);
    adminSelect?.addEventListener("change", updateAccountForm);
    appCredential?.addEventListener("change", updateAccountForm);
    certificateAction?.addEventListener("change", updateAccountForm);
    providerPreset?.addEventListener("change", () => {
      applyProviderPreset(providerPreset, form);
      updateAccountForm();
      updateSyncInterval();
    });
    updateAccountForm();
  }

  const notificationForm = document.querySelector('form[action="/settings/notifications"]');
  if (notificationForm) {
    const emailEnabled = notificationForm.querySelector('[name="email_enabled"]');
    const webhookEnabled = notificationForm.querySelector('[name="webhook_enabled"]');
    const emailOptions = notificationForm.querySelector("[data-email-options]");
    const webhookOptions = notificationForm.querySelector("[data-webhook-options]");
    const digest = notificationForm.querySelector('[name="digest"]');
    const digestTime = notificationForm.querySelector("[data-digest-time]");
    const digestWeekday = notificationForm.querySelector("[data-digest-weekday]");
    const updateNotificationVisibility = () => {
      if (emailOptions) emailOptions.hidden = !emailEnabled?.checked && emailOptions.dataset.managed !== "1";
      if (webhookOptions) {
        webhookOptions.hidden = !webhookEnabled?.checked && webhookOptions.dataset.managed !== "1";
      }
      if (digestTime) digestTime.hidden = digest?.value === "off";
      if (digestWeekday) digestWeekday.hidden = digest?.value !== "weekly";
    };
    emailEnabled?.addEventListener("change", updateNotificationVisibility);
    webhookEnabled?.addEventListener("change", updateNotificationVisibility);
    digest?.addEventListener("change", updateNotificationVisibility);
    updateNotificationVisibility();
  }

  const twoWayInput = document.querySelector('[name="two_way"]');
  const updateTwoWayAvailability = () => {
    if (!twoWayInput) return;
    const endpointType = prefix =>
      document.querySelector(`[name="${prefix}_type"]`)?.value || "none";
    const pairs = [
      ["mail_source", "mail_dest", ["imap", "gmail"], ["imap", "jmap"]],
      ["contacts_source", "contacts_dest", ["carddav"], ["carddav"]],
      ["calendars_source", "calendars_dest", ["caldav"], ["caldav"]]
    ];
    const mailSource = endpointType("mail_source");
    const mailDest = endpointType("mail_dest");
    const mailConfigured = mailSource !== "none" && mailDest !== "none";
    const mailEligible = ["imap", "gmail"].includes(mailSource) && ["imap", "jmap"].includes(mailDest);
    const available = (!mailConfigured || mailEligible) && pairs.some(([source, dest, sourceTypes, destTypes]) =>
      sourceTypes.includes(endpointType(source)) && destTypes.includes(endpointType(dest))
    );
    if (!available) twoWayInput.checked = false;
    twoWayInput.disabled = !available;
    const field = twoWayInput.closest(".check-field");
    if (field) field.hidden = !available;
  };
  const updateMigrationVisibility = () => {
    updateTwoWayAvailability();
    const type = prefix =>
      document.querySelector(`[name="${prefix}_type"]`)?.value || "none";
    const mailSource = type("mail_source");
    const mailOptions = document.querySelector("[data-mail-options]");
    if (mailOptions) mailOptions.hidden = mailSource === "none";
    for (const kind of ["contacts", "calendars"]) {
      const picker = document.querySelector(`[data-collection-picker="${kind}"]`);
      if (picker) picker.hidden = type(`${kind}_source`) === "none";
    }
    const settingsOptions = document.querySelector("[data-settings-options]");
    if (settingsOptions) {
      settingsOptions.hidden = type("settings_source") === "none"
        && type("settings_dest") === "none";
    }
    const contactsCalendars = document.querySelector("[data-contacts-calendars-options]");
    if (contactsCalendars) {
      contactsCalendars.hidden = type("contacts_source") === "none"
        && type("calendars_source") === "none";
    }
    const account = document.querySelector('[name="mail_source_account_id"]');
    const accountType = account?.selectedOptions[0]?.dataset.accountType || "";
    const mailGmailOptionsVisible = mailSource !== "none"
      && (["gmail", "mbox"].includes(mailSource)
        || ["google", "google_workspace"].includes(accountType));
    const settingsConfigured = ["settings_source", "settings_dest"]
      .some(prefix => type(prefix) !== "none");
    const settingsGmailOptionsVisible = ["settings_source", "settings_dest"]
      .some(prefix => type(prefix) === "gmail_api");
    const gmailLabelOptions = document.querySelector("[data-gmail-label-options]");
    if (gmailLabelOptions) gmailLabelOptions.hidden = !mailGmailOptionsVisible && !settingsConfigured;
    const gmailImportant = document.querySelector("[data-gmail-important]");
    if (gmailImportant) gmailImportant.hidden = !mailGmailOptionsVisible && !settingsGmailOptionsVisible;
    const gmailFolderNote = document.querySelector("[data-mail-gmail-note]");
    if (gmailFolderNote) gmailFolderNote.hidden = !mailGmailOptionsVisible;
    const settingsGmailHint = document.querySelector("[data-settings-gmail-hint]");
    if (settingsGmailHint) settingsGmailHint.hidden = !settingsConfigured;
    const syncFlags = document.querySelector('[name="sync_flags_labels"]');
    const removeStale = document.querySelector("[data-remove-stale-labels]");
    if (removeStale) {
      removeStale.hidden = mailSource === "none" || !syncFlags?.checked;
    }
    const deletionSafety = document.querySelector("[data-deletion-safety]");
    if (deletionSafety) deletionSafety.hidden = !twoWayInput?.checked;
    const twoWayOption = document.querySelector("[data-two-way-option]");
    const twoWayHint = document.querySelector("[data-two-way-hint]");
    const twoWayUnavailable = !twoWayInput || twoWayInput.disabled;
    if (twoWayOption) twoWayOption.hidden = twoWayUnavailable;
    if (twoWayHint) twoWayHint.hidden = twoWayUnavailable;
    const dedupScope = document.querySelector("[data-mail-dedup-scope]");
    if (dedupScope) dedupScope.hidden = mailSource === "none";
    const protonBridgeLayout = document.querySelector("[data-proton-bridge-layout]");
    if (protonBridgeLayout) protonBridgeLayout.hidden = mailSource !== "imap";
  };
  const updateEndpoint = (prefix) => {
    const select = document.querySelector(`select[name="${prefix}_type"]`);
    const fields = document.querySelector(`[data-endpoint-fields="${prefix}"]`);
    if (!select || !fields) {
      updateMigrationVisibility();
      return;
    }
    const type = select.value;
    const settingsEndpoint = prefix.startsWith("settings_");
    const photoOption = fields.closest(".endpoint-card")?.querySelector("[data-graph-contact-photos]");
    if (photoOption) photoOption.hidden = !["graph", "ews"].includes(type);
    const eventAttachmentOption = fields
      .closest(".endpoint-card")
      ?.querySelector("[data-graph-event-attachments]");
    if (eventAttachmentOption) eventAttachmentOption.hidden = !["graph", "ews"].includes(type);
    const account = document.querySelector(`[name="${prefix}_account_id"]`);
    const accountField = account?.closest("[data-saved-account-field]");
    if (type === "mbox" && account) account.value = "";
    if (accountField) accountField.hidden = ["none", "mbox"].includes(type);
    if (account) {
      const manualOption = account.querySelector('option[value=""]');
      if (manualOption) {
        manualOption.textContent = type === "gmail_api"
          ? "Select a saved Google account"
          : type === "graph_settings"
            ? "Select a saved Microsoft account"
            : type === "ews_settings"
              ? "Select a saved EWS account"
            : "Manual connection details";
      }
      for (const option of account.options) {
        if (!option.value) continue;
        option.hidden = (
          type === "gmail_api"
          && !["google", "google_workspace"].includes(option.dataset.accountType)
        ) || (
          type === "graph_settings"
          && !["microsoft", "microsoft_app"].includes(option.dataset.accountType)
        ) || (
          type === "ews_settings"
          && option.dataset.accountType !== "ews"
        );
      }
      if (account.selectedOptions[0]?.hidden) account.value = "";
    }
    const saved = account?.value;
    const settingsAccount = settingsEndpoint
      && ["gmail_api", "graph_settings", "ews_settings"].includes(type);
    fields.hidden = type === "none" || settingsAccount
      || (Boolean(saved) && !settingsEndpoint && !["file", "mbox"].includes(type));
    fields.querySelector(".imap-fields").hidden = !["imap", "gmail", "managesieve"].includes(type);
    fields.querySelector(".url-fields").hidden = !["jmap", "carddav", "caldav", "ews"].includes(type);
    const ewsAuth = fields.querySelector("[data-ews-auth]");
    if (ewsAuth) ewsAuth.hidden = type !== "ews";
    fields.querySelector(".credential-fields").hidden = settingsEndpoint
      ? Boolean(saved) || ["none", "file", "mbox", "graph"].includes(type)
      : ["none", "file", "mbox", "graph"].includes(type);
    const fileFields = fields.querySelector(".file-fields");
    if (fileFields) fileFields.hidden = type !== "file";
    const tokenField = fields.querySelector("[data-endpoint-token-field]");
    if (tokenField) tokenField.hidden = !["jmap", "carddav", "caldav"].includes(type);
    const urlInput = fields.querySelector(`[name="${prefix}_url"]`);
    if (urlInput) {
      urlInput.placeholder = type === "carddav"
        ? "https://dav.example.com/dav/card/"
        : type === "caldav"
          ? "https://dav.example.com/dav/cal/"
          : ["jmap", "ews", "ews_settings"].includes(type)
            ? type === "jmap" ? "https://mail.example.com" : "https://mail.example.com/EWS/Exchange.asmx"
            : "https://mail.example.com";
    }
    const actAsField = fields.closest("form")?.querySelector(`[name="${prefix}_act_as"]`)?.closest("[data-act-as-field]");
    const selectedAccount = account?.selectedOptions[0];
    const adminMode = selectedAccount?.dataset.adminMode || "";
    const accountType = selectedAccount?.dataset.accountType || "";
    const supportsActAs = selectedAccount?.dataset.actAs === "1";
    if (actAsField) {
      const delegatedMicrosoft = supportsActAs && !adminMode && accountType === "microsoft";
      const ewsMailbox = type === "ews" && (!saved || (accountType === "ews" && !adminMode));
      const graphSettingsDelegated = type === "graph_settings" && accountType === "microsoft";
      const ewsSettingsAccount = type === "ews_settings" && accountType === "ews";
      const label = actAsField.querySelector("span");
      const input = actAsField.querySelector("input");
      actAsField.hidden = graphSettingsDelegated
        || ((!saved || !supportsActAs) && !ewsMailbox && !ewsSettingsAccount)
        || fields.closest("form")?.dataset.bulk === "true";
      input.required = type === "graph_settings" && accountType === "microsoft_app";
      label.textContent = ewsMailbox
        ? "Mailbox address (optional)"
        : type === "graph_settings" && accountType === "microsoft_app"
          ? "Mailbox address (required)"
          : delegatedMicrosoft ? "Shared mailbox (optional)" : "Act as mailbox";
      input.placeholder = "user@example.com";
      if (actAsField.hidden) input.value = "";
    }
    const mboxFields = fields.querySelector(".mbox-fields");
    if (mboxFields) mboxFields.hidden = type !== "mbox";
    const insecureTls = fields.querySelector(`[name="${prefix}_insecure_tls"]`)?.closest(".check-field");
    if (insecureTls) insecureTls.hidden = ["none", "file", "mbox", "graph"].includes(type);
    const endpointCard = fields.closest(".endpoint-card");
    const testButton = endpointCard?.querySelector(".test-endpoint");
    const presetRow = endpointCard?.querySelector("[data-preset-row]");
    const presetPicker = endpointCard?.querySelector("[data-provider-preset]");
    const presetCount = refreshProviderPreset(presetPicker, type);
    const presetField = endpointCard?.querySelector("[data-provider-preset-field]");
    if (presetField) presetField.hidden = !presetCount || Boolean(saved);
    if (testButton) testButton.hidden = ["none", "mbox"].includes(type);
    if (presetRow) {
      presetRow.hidden = !presetCount && (!testButton || testButton.hidden);
    }
    const testResult = endpointCard?.querySelector("[data-endpoint-test-result]");
    if (testResult) testResult.hidden = ["none", "mbox"].includes(type);
    updateMigrationVisibility();
  };
  document.querySelectorAll("[data-endpoint-type]").forEach(select => {
    select.addEventListener("change", () => updateEndpoint(select.name.replace(/_type$/, "")));
    updateEndpoint(select.name.replace(/_type$/, ""));
  });
  document.querySelectorAll("[data-saved-account]").forEach(select => {
    select.addEventListener("change", () => {
      const prefix = select.name.replace(/_account_id$/, "");
      updateEndpoint(prefix);
    });
    updateEndpoint(select.name.replace(/_account_id$/, ""));
  });
  twoWayInput?.addEventListener("change", updateMigrationVisibility);
  document.querySelector('[name="sync_flags_labels"]')
    ?.addEventListener("change", updateMigrationVisibility);
  document.querySelectorAll("[data-endpoint-type], [data-saved-account]").forEach(select => {
    select.addEventListener("change", updateMigrationVisibility);
  });
  updateMigrationVisibility();

  document.querySelectorAll("[data-import-files]").forEach(block => {
    const prefix = block.dataset.importFiles;
    const button = block.querySelector("[data-refresh-import-files]");
    const status = block.querySelector("[data-import-files-status]");
    const list = block.querySelector("[data-import-files-list]");
    const endpointType = document.querySelector(`[name="${prefix}_type"]`);
    let loaded = false;
    const loadFiles = async () => {
      const selected = loaded
        ? new Set([...list.querySelectorAll('input[type="checkbox"]:checked')].map(input => input.value))
        : new Set(JSON.parse(block.dataset.selectedFiles || "[]"));
      button.disabled = true;
      status.textContent = "Loading import files…";
      status.className = "test-result";
      list.replaceChildren();
      try {
        const response = await fetch("/api/import-files");
        const data = await response.json();
        if (!data.ok) {
          status.textContent = data.detail || "Could not list import files.";
          status.classList.add("failure");
          return;
        }
        loaded = true;
        status.textContent = data.files.length ? "" : "No supported Takeout files found.";
        for (const file of data.files) {
          const label = document.createElement("label");
          label.className = "check-field";
          const checkbox = document.createElement("input");
          checkbox.type = "checkbox";
          checkbox.name = `${prefix}_import_files`;
          checkbox.value = file.path;
          checkbox.checked = selected.has(file.path);
          const text = document.createElement("span");
          text.textContent = `${file.name} (${file.size.toLocaleString()} bytes)`;
          label.append(checkbox, text);
          list.append(label);
        }
      } catch (_) {
        status.textContent = "Could not reach the import-file service.";
        status.classList.add("failure");
      } finally {
        button.disabled = false;
      }
    };
    button.addEventListener("click", loadFiles);
    endpointType?.addEventListener("change", () => {
      if (endpointType.value === "mbox") loadFiles();
    });
    if (endpointType?.value === "mbox") loadFiles();
  });

  const syncIntervalField = document.querySelector('[name="sync_interval_minutes"]')?.closest(".field");
  const updateSyncInterval = () => {
    const mailSource = document.querySelector('[name="mail_source_type"]')?.value;
    const otherSources = ["contacts", "calendars"].map(
      kind => document.querySelector(`[name="${kind}_source_type"]`)?.value || "none"
    );
    if (syncIntervalField) {
      syncIntervalField.hidden = mailSource === "mbox"
        && otherSources.every(type => type === "none" || type === "file");
    }
  };
  document.querySelectorAll('[name$="_source_type"]').forEach(select => {
    select.addEventListener("change", updateSyncInterval);
  });
  updateSyncInterval();

  document.querySelectorAll("[data-provider-preset][data-target]:not([data-target='account'])").forEach(picker => {
    picker.addEventListener("change", () => {
      const prefix = picker.dataset.target;
      applyProviderPreset(picker, picker.closest("form"), prefix);
      updateEndpoint(prefix);
      updateSyncInterval();
    });
  });

  const bulkUserInputError = message => Object.assign(new Error(message), {name: "BulkUserInputError"});
  const bulkUserMailboxes = form => {
    const line = (form.querySelector('[name="users"]')?.value || "")
      .split(/\r?\n/)
      .map(value => value.trim())
      .find(value => value && !value.startsWith("#"));
    if (!line) throw bulkUserInputError("Enter at least one user to test the connection.");

    let addresses;
    if (line.includes("->") || line.includes("→")) {
      const groups = line.split(/\s*(?:->|→)\s*/);
      if (groups.length !== 2 || groups.some(group => !group.trim())) {
        throw bulkUserInputError("Enter a valid first user line to test the connection.");
      }
      addresses = groups.flatMap(group => group.trim().split(/[\s,]+/).filter(Boolean));
    } else if (line.includes(",")) {
      const groups = line.split(",");
      if (groups.length !== 2 || groups.some(group => !group.trim())) {
        throw bulkUserInputError("Enter a valid first user line to test the connection.");
      }
      addresses = groups.flatMap(group => group.trim().split(/\s+/).filter(Boolean));
    } else {
      addresses = line.split(/\s+/);
    }
    const explicitPair = line.includes(",") || line.includes("->") || line.includes("→");
    if (addresses.length > 2 || !addresses[0] || (explicitPair && addresses.length !== 2)) {
      throw bulkUserInputError("Enter a valid first user line to test the connection.");
    }
    return {source: addresses[0], dest: addresses[1] || addresses[0]};
  };
  const actionErrorMessage = (error, fallback) => (
    error?.name === "BulkUserInputError" ? error.message : fallback
  );
  const endpointFromForm = (form, prefix) => {
    const type = value(`${prefix}_type`);
    if (!type || type === "none") return null;
    const settingsAccount = prefix.startsWith("settings_")
      && ["gmail_api", "graph_settings", "ews_settings"].includes(type);
    const account = form.querySelector(`[name="${prefix}_account_id"]`);
    const accountType = account?.selectedOptions[0]?.dataset.accountType || "";
    let actAs = value(`${prefix}_act_as`);
    if (
      form.dataset.bulk === "true"
      && !actAs.trim()
      && !(type === "graph_settings" && accountType === "microsoft")
    ) {
      const mailboxes = bulkUserMailboxes(form);
      actAs = prefix.endsWith("_source") ? mailboxes.source : mailboxes.dest;
    }
    return {type, host: settingsAccount ? "" : value(`${prefix}_host`),
      account_id: Number(value(`${prefix}_account_id`) || 0) || null,
      port: settingsAccount ? 0 : Number(value(`${prefix}_port`) || 0),
      security: settingsAccount
        ? "ssl"
        : value(`${prefix}_security`) || (type === "managesieve" ? "starttls" : "ssl"),
      username: settingsAccount ? "" : value(`${prefix}_username`),
      password: settingsAccount ? "" : value(`${prefix}_password`),
      act_as: actAs,
      token: settingsAccount ? "" : value(`${prefix}_token`),
      url: settingsAccount ? "" : value(`${prefix}_url`),
      ews_auth: value(`${prefix}_ews_auth`),
      insecure_tls: !settingsAccount
        && Boolean(form.querySelector(`[name="${prefix}_insecure_tls"]`)?.checked),
      files: [...form.querySelectorAll(
        `[name="${prefix}_import_files"]:checked, [name="${prefix}_kept_files"]:checked`
      )].map(input => input.value),
      staged_files: [...form.querySelectorAll(`[name="${prefix}_staged_files"]`)].map(input => input.value)};
  };

  const uploadControlStates = new WeakMap();
  document.querySelectorAll(
    'input[type="file"][name="contacts_source_files"], '
    + 'input[type="file"][name="calendars_source_files"], '
    + 'input[type="file"][name="mail_source_files"]'
  ).forEach(input => {
    const form = input.form;
    const prefix = input.name.replace(/_files$/, "");
    const [kind, side] = prefix.split("_");
    const stagedFiles = form.querySelector(`[data-staged-files="${prefix}"]`);
    const status = form.querySelector(`[data-upload-status="${prefix}"]`);
    input.addEventListener("change", async () => {
      const files = [...input.files];
      if (!files.length) return;
      const inFlight = Number(form.dataset.uploadsInFlight || "0");
      if (inFlight === 0) {
        const controls = [...form.querySelectorAll(
          'button:not([type]), button[type="submit"], input[type="submit"], [data-load-collections], #load-folders'
        )];
        uploadControlStates.set(form, controls.map(control => [control, control.disabled]));
        controls.forEach(control => { control.disabled = true; });
      }
      form.dataset.uploadsInFlight = String(inFlight + 1);
      status.className = "test-result";
      status.replaceChildren();
      const progress = document.createElement("progress");
      progress.max = 100;
      progress.value = 0;
      const progressText = document.createElement("span");
      progressText.textContent = "Uploading 0%";
      status.append(progress, progressText);
      try {
        const uploaded = await new Promise((resolve, reject) => {
          const xhr = new XMLHttpRequest();
          const body = new FormData();
          body.append("kind", kind);
          body.append("side", side);
          files.forEach(file => body.append("files", file, file.name));
          xhr.open("POST", "/api/uploads");
          xhr.setRequestHeader("X-CSRF-Token", csrfToken);
          xhr.upload.addEventListener("progress", event => {
            if (!event.lengthComputable) return;
            const percent = Math.round(event.loaded * 100 / event.total);
            progress.value = percent;
            progressText.textContent = `Uploading ${percent}%`;
          });
          xhr.addEventListener("load", () => {
            let data;
            try {
              data = JSON.parse(xhr.responseText);
            } catch (_) {
              reject(new Error("Could not read the upload response."));
              return;
            }
            if (xhr.status >= 200 && xhr.status < 300 && data.ok) resolve(data);
            else reject(new Error(data.detail || "The upload failed."));
          });
          xhr.addEventListener("error", () => reject(new Error("Could not upload the selected files.")));
          xhr.send(body);
        });
        if (kind !== "mail") stagedFiles.replaceChildren();
        for (const file of uploaded.files) {
          const row = document.createElement("div");
          row.className = "staged-file";
          const hidden = document.createElement("input");
          hidden.type = "hidden";
          hidden.name = `${prefix}_staged_files`;
          hidden.value = file.id;
          const label = document.createElement("span");
          label.textContent = `Uploaded: ${file.name}`;
          const remove = document.createElement("button");
          remove.className = "text-button";
          remove.type = "button";
          remove.dataset.removeStagedFile = "";
          remove.textContent = "Remove";
          row.append(hidden, label, remove);
          stagedFiles.append(row);
        }
        status.replaceChildren();
      } catch (error) {
        status.className = "test-result failure";
        status.textContent = actionErrorMessage(error, "Could not upload the selected files.");
      } finally {
        input.value = "";
        const remaining = Math.max(0, Number(form.dataset.uploadsInFlight || "1") - 1);
        form.dataset.uploadsInFlight = String(remaining);
        if (remaining === 0) {
          for (const [control, disabled] of uploadControlStates.get(form) || []) {
            control.disabled = disabled;
          }
          uploadControlStates.delete(form);
        }
      }
    });
  });
  document.addEventListener("click", event => {
    const remove = event.target.closest("[data-remove-staged-file]");
    if (remove) remove.closest(".staged-file")?.remove();
  });

  const folderOptionsFromForm = form => {
    const folderMap = {};
    const mapText = form.querySelector('[name="folder_map"]')?.value || "";
    mapText.split(/\r?\n/).forEach(line => {
      if (line.trim().startsWith("#")) return;
      const separator = line.indexOf("=>");
      if (separator < 0) return;
      const key = line.slice(0, separator).trim();
      if (key) folderMap[key] = line.slice(separator + 2).trim();
    });
    const excluded = form.querySelector('[name="exclude_folders"]')?.value || "";
    const checked = name => Boolean(form.querySelector(`[name="${name}"]`)?.checked);
    return {
      folder_map: folderMap,
      exclude_folders: excluded.split(/\r?\n/).map(line => line.trim()).filter(Boolean),
      include_spam: checked("include_spam"),
      include_trash: checked("include_trash"),
      proton_bridge_layout: checked("proton_bridge_layout"),
      gmail_important_as_folder: checked("gmail_important_as_folder"),
      archive_target: value("archive_target") || "@archive"
    };
  };

  const collectionOptionsFromForm = form => {
    const parseMap = name => {
      const mapping = {};
      (form.querySelector(`[name="${name}"]`)?.value || "").split(/\r?\n/).forEach(line => {
        if (line.trim().startsWith("#")) return;
        const separator = line.indexOf("=>");
        if (separator < 0) return;
        const key = line.slice(0, separator).trim();
        if (key) mapping[key] = line.slice(separator + 2).trim();
      });
      return mapping;
    };
    const parseExcluded = name => (form.querySelector(`[name="${name}"]`)?.value || "")
      .split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    return {
      address_book_map: parseMap("address_book_map"),
      exclude_address_books: parseExcluded("exclude_address_books"),
      calendar_map: parseMap("calendar_map"),
      exclude_calendars: parseExcluded("exclude_calendars")
    };
  };

  document.querySelectorAll(".test-endpoint").forEach(button => {
    button.addEventListener("click", async () => {
      const prefix = `${button.dataset.kind}_${button.dataset.side}`;
      const form = button.closest("form");
      const result = button.closest(".endpoint-card").querySelector(":scope > .test-result");
      button.disabled = true; result.textContent = "Testing connection…"; result.className = "test-result";
      try {
        const endpoint = endpointFromForm(form, prefix);
        const response = await fetch("/api/test", {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": csrfToken},
          body: JSON.stringify({kind: button.dataset.kind, side: button.dataset.side, endpoint,
            mail_endpoints: {
              source: endpointFromForm(form, "mail_source"),
              dest: endpointFromForm(form, "mail_dest")
            },
            options: folderOptionsFromForm(form), job_id: form.dataset.jobId || null})});
        const data = await response.json();
        result.classList.add(data.ok ? "success" : "failure");
        result.textContent = data.detail + (data.folders?.length ? ` · ${data.folders.map(x => x.source).join(", ")}` : "");
      } catch (error) {
        result.classList.add("failure");
        result.textContent = actionErrorMessage(error, "Could not reach the test endpoint.");
      } finally { button.disabled = false; }
    });
  });

  const picker = document.querySelector("#folder-picker");
  if (picker) {
    const form = picker.closest("form");
    const loadButton = picker.querySelector("#load-folders");
    const status = picker.querySelector("#folder-picker-status");
    const destStatus = picker.querySelector("#folder-picker-dest-status");
    const result = picker.querySelector("#folder-picker-result");
    const datalist = picker.querySelector("#dest-folder-options");
    const folderMap = form.querySelector('[name="folder_map"]');
    const excludeFolders = form.querySelector('[name="exclude_folders"]');
    let sourceRows = null;
    let destFolders = [];

    const parseMap = () => {
      const mapping = new Map();
      (folderMap.value || "").split(/\r?\n/).forEach(line => {
        if (line.trim().startsWith("#")) return;
        const separator = line.indexOf("=>");
        if (separator < 0) return;
        const key = line.slice(0, separator).trim();
        if (key) mapping.set(key, line.slice(separator + 2).trim());
      });
      return mapping;
    };
    const parseExcluded = () => new Set(
      (excludeFolders.value || "").split(/\r?\n/).map(line => line.trim()).filter(Boolean)
    );
    const checkbox = name => form.querySelector(`[name="${name}"]`);
    const effectiveIncluded = (row, mapping, excluded) => {
      const gmailSource = ["gmail", "mbox"].includes(value("mail_source_type"));
      if (gmailSource && ["spam", "trash"].includes(row.kind)) {
        const option = row.kind === "spam" ? "include_spam" : "include_trash";
        return Boolean(checkbox(option)?.checked);
      }
      if (excluded.has(row.key)) return false;
      if (mapping.has(row.key)) return Boolean(mapping.get(row.key));
      if (row.kind === "spam") return Boolean(checkbox("include_spam")?.checked);
      if (row.kind === "trash") return Boolean(checkbox("include_trash")?.checked);
      if (row.kind === "important") return Boolean(checkbox("gmail_important_as_folder")?.checked);
      return true;
    };
    const refreshChecks = () => {
      const mapping = parseMap();
      const excluded = parseExcluded();
      for (const row of result.querySelectorAll("tr[data-folder-key]")) {
        const includeBox = row.querySelector('input[type="checkbox"]');
        includeBox.checked = effectiveIncluded(
          {key: row.dataset.folderKey, kind: row.dataset.folderKind},
          mapping,
          excluded
        );
      }
    };
    const defaultPlaceholder = target => ({
      "@inbox": "Inbox",
      "@sent": "Sent",
      "@drafts": "Drafts",
      "@trash": "Trash",
      "@junk": "Junk",
      "@archive": "Archive"
    })[target] || target || "";

    const syncTextareas = (toggledKey = null, included = false) => {
      if (!sourceRows) return;
      const rowElements = [...result.querySelectorAll("tr[data-folder-key]")];
      const rowKeys = new Set(rowElements.map(row => row.dataset.folderKey));
      const excludes = new Set(parseExcluded());
      for (const row of rowElements) {
        const key = row.dataset.folderKey;
        const kind = row.dataset.folderKind;
        if (kind === "normal") {
          if (row.querySelector("input[type=checkbox]").checked) excludes.delete(key);
          else excludes.add(key);
        } else if (key === toggledKey && ["spam", "trash", "important"].includes(kind)) {
          if (included) excludes.delete(key);
          else excludes.add(key);
        }
      }
      excludeFolders.value = [...excludes].join("\n");

      const mappings = rowElements
        .map(row => ({
          key: row.dataset.folderKey,
          dest: row.querySelector("input[type=text]").value.trim()
        }))
        .filter(row => row.dest);
      for (const [key, dest] of parseMap()) {
        if (!rowKeys.has(key)) mappings.push({key, dest});
      }
      folderMap.value = mappings.map(row => `${row.key} => ${row.dest}`).join("\n");
    };

    const renderRows = () => {
      const gmailSource = ["gmail", "mbox"].includes(value("mail_source_type"));
      if (!sourceRows) return;
      const mapping = parseMap();
      const excluded = parseExcluded();
      const rows = [...sourceRows];
      const sourceKeys = new Set(sourceRows.map(row => row.key));
      for (const key of new Set([...mapping.keys(), ...excluded])) {
        if (!sourceKeys.has(key)) {
          rows.push({
            key, name: key, kind: "normal", default_target: "",
            included: !excluded.has(key), dest: mapping.get(key) || "", missing: true
          });
        }
      }
      datalist.replaceChildren(...destFolders.map(name => {
        const option = document.createElement("option");
        option.value = name;
        return option;
      }));
      result.replaceChildren();
      const table = document.createElement("table");
      table.className = "folder-picker-table";
      table.innerHTML = "<thead><tr><th>Include</th><th>Source folder</th><th>Destination</th></tr></thead>";
      const body = document.createElement("tbody");
      const twoWay = Boolean(checkbox("two_way")?.checked);
      for (const row of rows) {
        const tr = document.createElement("tr");
        tr.dataset.folderKey = row.key;
        tr.dataset.folderKind = row.kind;

        const includeCell = document.createElement("td");
        const includeLabel = document.createElement("label");
        includeLabel.className = "check-field folder-include";
        const includeBox = document.createElement("input");
        includeBox.type = "checkbox";
        includeBox.checked = effectiveIncluded(row, mapping, excluded);
        includeBox.disabled = row.kind === "trash" && twoWay;
        includeBox.setAttribute("aria-label", `Include ${row.name}`);
        includeLabel.append(includeBox);
        includeCell.append(includeLabel);

        const sourceCell = document.createElement("td");
        const sourceName = document.createElement("span");
        sourceName.className = "scope-name";
        sourceName.textContent = row.name;
        sourceCell.append(sourceName);
        if (row.missing) {
          const missing = document.createElement("span");
          missing.className = "folder-missing-tag";
          missing.textContent = "not found on source";
          sourceCell.append(missing);
        }
        if (row.kind === "trash" && twoWay) {
          const note = document.createElement("small");
          note.className = "muted";
          note.textContent = "Trash isn't copied in two-way sync";
          sourceCell.append(note);
        }

        const destCell = document.createElement("td");
        const destInput = document.createElement("input");
        destInput.type = "text";
        destInput.setAttribute("list", "dest-folder-options");
        destInput.setAttribute("aria-label", `Destination for ${row.name}`);
        destInput.placeholder = defaultPlaceholder(row.default_target);
        destInput.value = mapping.get(row.key) || "";
        destCell.append(destInput);
        tr.append(includeCell, sourceCell, destCell);
        body.append(tr);

        includeBox.addEventListener("change", () => {
          const special = ["spam", "trash", "important"].includes(row.kind);
          if (special && (includeBox.checked || gmailSource)) {
            const option = {
              spam: "include_spam",
              trash: "include_trash",
              important: "gmail_important_as_folder"
            }[row.kind];
            checkbox(option).checked = includeBox.checked;
          }
          const toggleExclusion = special
            && (includeBox.checked || !gmailSource || row.kind === "important");
          syncTextareas(toggleExclusion ? row.key : null, includeBox.checked);
          if (special) {
            renderRows();
            result.querySelector(
              `tr[data-folder-key="${CSS.escape(row.key)}"] input[type="checkbox"]`
            )?.focus();
          }
        });
        destInput.addEventListener("input", () => {
          const gmailFlagOnly = gmailSource && ["spam", "trash"].includes(row.kind);
          const special = ["spam", "trash", "important"].includes(row.kind);
          if (special && !gmailFlagOnly && includeBox.checked && !destInput.value.trim()) {
            const option = {
              spam: "include_spam",
              trash: "include_trash",
              important: "gmail_important_as_folder"
            }[row.kind];
            checkbox(option).checked = true;
          }
          syncTextareas();
          refreshChecks();
        });
      }
      table.append(body);
      result.append(table);
    };

    loadButton.addEventListener("click", async () => {
      loadButton.disabled = true;
      status.className = "test-result";
      destStatus.className = "test-result";
      status.textContent = "Loading source folders…";
      destStatus.textContent = "";
      try {
        const response = await fetch("/api/folders", {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-CSRF-Token": csrfToken},
          body: JSON.stringify({
            source: endpointFromForm(form, "mail_source"),
            dest: endpointFromForm(form, "mail_dest"),
            job_id: form.dataset.jobId || null,
            options: folderOptionsFromForm(form)
          })
        });
        const data = await response.json();
        status.textContent = data.detail || "Could not load source folders.";
        status.classList.add(data.ok ? "success" : "failure");
        destStatus.textContent = data.dest_detail || (
          data.dest_folders?.length ? `Loaded ${data.dest_folders.length} destination folders.` : ""
        );
        if (data.dest_detail) destStatus.classList.add("failure");
        sourceRows = data.ok ? (data.rows || []).filter(row => !row.missing) : null;
        destFolders = data.dest_folders || [];
        if (!data.ok) result.replaceChildren();
        renderRows();
      } catch (error) {
        sourceRows = null;
        result.replaceChildren();
        status.className = "test-result failure";
        status.textContent = actionErrorMessage(error, "Could not reach the folder service.");
        destStatus.textContent = "";
      } finally {
        loadButton.disabled = false;
      }
    });

    folderMap.addEventListener("input", renderRows);
    excludeFolders.addEventListener("input", renderRows);
    ["include_spam", "include_trash", "gmail_important_as_folder"].forEach(name => {
      checkbox(name).addEventListener("change", () => {
        refreshChecks();
      });
    });
    checkbox("two_way")?.addEventListener("change", renderRows);
    form.querySelector('[name="mail_source_type"]').addEventListener("change", renderRows);
    renderRows();
  }

  document.querySelectorAll("[data-collection-picker]").forEach(picker => {
    const kind = picker.dataset.collectionPicker;
    const form = picker.closest("form");
    const mapField = kind === "contacts" ? "address_book_map" : "calendar_map";
    const excludeField = kind === "contacts" ? "exclude_address_books" : "exclude_calendars";
    const mapTextarea = form.querySelector(`[name="${mapField}"]`);
    const excludeTextarea = form.querySelector(`[name="${excludeField}"]`);
    const loadButton = picker.querySelector("[data-load-collections]");
    const sourceStatus = picker.querySelector("[data-collection-source-status]");
    const destStatus = picker.querySelector("[data-collection-dest-status]");
    const result = picker.querySelector("[data-collection-result]");
    const datalist = picker.querySelector("datalist");
    let sourceRows = null;
    let destCollections = [];

    const parseMap = () => {
      const mapping = new Map();
      (mapTextarea.value || "").split(/\r?\n/).forEach(line => {
        if (line.trim().startsWith("#")) return;
        const separator = line.indexOf("=>");
        if (separator < 0) return;
        const key = line.slice(0, separator).trim();
        if (key) mapping.set(key, line.slice(separator + 2).trim());
      });
      return mapping;
    };
    const parseExcluded = () => new Set(
      (excludeTextarea.value || "").split(/\r?\n/).map(line => line.trim()).filter(Boolean)
    );
    const effectiveIncluded = (key, mapping, excluded) => {
      if (excluded.has(key)) return false;
      return !mapping.has(key) || Boolean(mapping.get(key).trim());
    };
    const syncTextareas = () => {
      if (!sourceRows) return;
      const rowElements = [...result.querySelectorAll("tr[data-collection-key]")];
      const rowKeys = new Set(rowElements.map(row => row.dataset.collectionKey));
      const excluded = parseExcluded();
      for (const row of rowElements) {
        const key = row.dataset.collectionKey;
        if (row.querySelector('input[type="checkbox"]').checked) excluded.delete(key);
        else excluded.add(key);
      }
      excludeTextarea.value = [...excluded].join("\n");

      const mappings = rowElements
        .map(row => ({
          key: row.dataset.collectionKey,
          dest: row.querySelector('input[type="text"]').value.trim()
        }))
        .filter(row => row.dest);
      for (const [key, dest] of parseMap()) {
        if (!rowKeys.has(key)) mappings.push({key, dest});
      }
      mapTextarea.value = mappings.map(row => `${row.key} => ${row.dest}`).join("\n");
    };
    const renderRows = ({preserveFocus = false, focusKey = null, focusType = null} = {}) => {
      if (!sourceRows) return;
      const active = document.activeElement;
      const activeRow = active?.closest("tr[data-collection-key]");
      const activeKey = activeRow?.dataset.collectionKey;
      const activeIsDestination = active?.matches('input[type="text"][data-collection-key]');
      const selectionStart = activeIsDestination ? active.selectionStart : null;
      const selectionEnd = activeIsDestination ? active.selectionEnd : null;
      const mapping = parseMap();
      const excluded = parseExcluded();
      const rows = [...sourceRows];
      const sourceKeys = new Set(rows.map(row => row.key));
      for (const key of new Set([...mapping.keys(), ...excluded])) {
        if (!sourceKeys.has(key)) {
          rows.push({
            key,
            name: key,
            default_target: key.trim() || (kind === "contacts" ? "Contacts" : "Calendar"),
            included: effectiveIncluded(key, mapping, excluded),
            dest: mapping.get(key) || "",
            missing: true
          });
        }
      }
      rows.sort((left, right) =>
        Number(left.missing) - Number(right.missing) || left.name.localeCompare(right.name, undefined, {sensitivity: "base"})
      );
      datalist.replaceChildren(...destCollections.map(name => {
        const option = document.createElement("option");
        option.value = name;
        return option;
      }));
      result.replaceChildren();
      const table = document.createElement("table");
      table.className = "folder-picker-table";
      table.innerHTML = "<thead><tr><th>Include</th><th>Source collection</th><th>Destination</th></tr></thead>";
      const body = document.createElement("tbody");

      for (const row of rows) {
        const tr = document.createElement("tr");
        tr.dataset.collectionKey = row.key;

        const includeCell = document.createElement("td");
        const includeLabel = document.createElement("label");
        includeLabel.className = "check-field folder-include";
        const includeBox = document.createElement("input");
        includeBox.type = "checkbox";
        includeBox.checked = effectiveIncluded(row.key, mapping, excluded);
        includeBox.dataset.collectionKey = row.key;
        includeBox.setAttribute("aria-label", `Include ${row.name}`);
        includeLabel.append(includeBox);
        includeCell.append(includeLabel);

        const sourceCell = document.createElement("td");
        const sourceName = document.createElement("span");
        sourceName.className = "scope-name";
        sourceName.textContent = row.name;
        sourceCell.append(sourceName);
        if (row.missing) {
          const missing = document.createElement("span");
          missing.className = "folder-missing-tag";
          missing.textContent = "not found on source";
          sourceCell.append(missing);
        }

        const destCell = document.createElement("td");
        const destInput = document.createElement("input");
        destInput.type = "text";
        destInput.setAttribute("list", datalist.id);
        destInput.setAttribute("aria-label", `Destination for ${row.name}`);
        destInput.placeholder = row.default_target || "";
        destInput.value = mapping.get(row.key) || "";
        destInput.dataset.collectionKey = row.key;
        destCell.append(destInput);
        tr.append(includeCell, sourceCell, destCell);
        body.append(tr);

        includeBox.addEventListener("change", () => {
          syncTextareas();
          renderRows({focusKey: row.key, focusType: "checkbox"});
        });
        destInput.addEventListener("input", () => {
          syncTextareas();
          includeBox.checked = effectiveIncluded(row.key, parseMap(), parseExcluded());
        });
      }

      table.append(body);
      result.append(table);
      const restoreKey = focusKey || (preserveFocus && activeIsDestination ? activeKey : null);
      const restoreType = focusType || (preserveFocus && activeIsDestination ? "text" : null);
      if (restoreKey && restoreType) {
        const restoredRow = [...result.querySelectorAll("tr[data-collection-key]")]
          .find(row => row.dataset.collectionKey === restoreKey);
        const restoredInput = restoredRow?.querySelector(
          restoreType === "checkbox" ? 'input[type="checkbox"]' : 'input[type="text"]'
        );
        restoredInput?.focus();
        if (restoredInput && restoreType === "text" && selectionStart !== null) {
          restoredInput.setSelectionRange(selectionStart, selectionEnd);
        }
      }
    };

    loadButton.addEventListener("click", async () => {
      loadButton.disabled = true;
      sourceStatus.className = "test-result";
      destStatus.className = "test-result";
      sourceStatus.textContent = "Loading source collections…";
      destStatus.textContent = "";
      try {
        const response = await fetch("/api/collections", {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-CSRF-Token": csrfToken},
          body: JSON.stringify({
            kind,
            source: endpointFromForm(form, `${kind}_source`),
            dest: endpointFromForm(form, `${kind}_dest`),
            mail_endpoints: {
              source: endpointFromForm(form, "mail_source"),
              dest: endpointFromForm(form, "mail_dest")
            },
            job_id: form.dataset.jobId || null,
            options: collectionOptionsFromForm(form)
          })
        });
        const data = await response.json();
        sourceStatus.textContent = data.detail || "Could not load source collections.";
        sourceStatus.classList.add(data.ok ? "success" : "failure");
        destStatus.textContent = data.dest_detail || `Loaded ${(data.dest_collections || []).length} destination collections.`;
        if (data.dest_detail) destStatus.classList.add("failure");
        sourceRows = data.ok ? data.rows || [] : null;
        destCollections = data.dest_collections || [];
        if (!data.ok) result.replaceChildren();
        renderRows();
      } catch (error) {
        sourceRows = null;
        result.replaceChildren();
        sourceStatus.className = "test-result failure";
        sourceStatus.textContent = actionErrorMessage(error, "Could not reach the collection service.");
        destStatus.textContent = "";
      } finally {
        loadButton.disabled = false;
      }
    });

    mapTextarea.addEventListener("input", () => renderRows({preserveFocus: true}));
    excludeTextarea.addEventListener("input", () => renderRows({preserveFocus: true}));
  });

  function value(name) { return document.querySelector(`[name="${name}"]`)?.value || ""; }
});
