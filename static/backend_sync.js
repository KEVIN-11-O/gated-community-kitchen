/**
 * Backend synchronization bridge for Gated Community Kitchen.
 * Connects the exact frontend UI to Flask + MongoDB REST endpoints
 * (/api/bootstrap, /api/auth/login, /api/auth/logout, /api/sync, /api/search/parse).
 */
(function () {
  "use strict";
  window.__gckBackendSyncLoaded = true;
  let origAdvanceDelivery = null;
  let origResetDelivery = null;
  // Role of the signed-in session ("" when nobody is signed in). loggedInRole defaults to "customer" even
  // before login, so it cannot tell whether a role-only endpoint may be called.
  let sessionRole = "";

  async function apiJson(url, options) {
    const resp = await fetch(url, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options && options.headers ? options.headers : {}) },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `Request failed (${resp.status})`);
    }
    return data;
  }

  function applyRoleIsolationUI(role, user) {
    loggedInRole = role;
    sessionRole = role || "";
    const isAdmin = loggedInRole === "admin";
    ["customer", "chef", "delivery", "admin"].forEach((r) => {
      const btn = document.getElementById(`nav-${r}`);
      if (btn) btn.classList.toggle("d-none", !isAdmin && r !== loggedInRole);
    });
    const navCartBtn = document.getElementById("navCartBtn");
    const navOrdersBtn = document.getElementById("navOrdersBtn");
    const navWalletPill = document.getElementById("navWalletPill");
    const navRoleSubtitle = document.getElementById("navRoleSubtitle");
    const custNavLinks = document.getElementById("customerTopNavLinks");
    // Cart, wallet and the resident page links are for customers only (never an admin, chef or rider).
    window.gckSessionUser = user || window.gckSessionUser || null;
    if (navCartBtn) navCartBtn.classList.toggle("d-none", loggedInRole !== "customer");
    if (navOrdersBtn) navOrdersBtn.classList.toggle("d-none", loggedInRole !== "customer");
    if (navWalletPill) navWalletPill.classList.toggle("d-none", loggedInRole !== "customer");
    if (custNavLinks) custNavLinks.classList.toggle("d-none", loggedInRole !== "customer");
    if (navRoleSubtitle) {
      navRoleSubtitle.textContent = user
        ? `${loggedInRole.toUpperCase()} Portal • ${user.name} (${user.flat_no})`
        : `${loggedInRole.toUpperCase()} Portal`;
    }
    if (user) {
      const userAvatar = user.profile_picture || user.profile_pic || "";
      customerProfileData.name = user.name || customerProfileData.name;
      customerProfileData.email = user.email || customerProfileData.email;
      customerProfileData.block = user.block || customerProfileData.block;
      customerProfileData.flat_no = user.flat_no || customerProfileData.flat_no;
      if (userAvatar) {
        customerProfileData.profile_picture = userAvatar;
        const navAv = document.getElementById("navProfileAvatar");
        if (navAv) navAv.src = userAvatar;
        const navName = document.getElementById("navProfileName");
        if (navName && user.name) navName.textContent = user.name.split(" ")[0] || "Profile";
      }
      if (user.role === "chef" && typeof chefProfileData === "object") {
        chefProfileData.name = user.name || chefProfileData.name;
        chefProfileData.kitchen_name = user.kitchen_name || chefProfileData.kitchen_name;
        if (userAvatar) chefProfileData.profile_pic = userAvatar;
      }
      if (user.role === "delivery" && typeof deliveryProfileData === "object") {
        deliveryProfileData.name = user.name || deliveryProfileData.name;
        deliveryProfileData.email = user.email || deliveryProfileData.email;
        if (userAvatar) {
          deliveryProfileData.profile_picture = userAvatar;
          const delAv = document.getElementById("delHeaderAvatar");
          if (delAv) delAv.src = userAvatar;
        }
      }
    }
    if (typeof window.applyRoleHeader === "function") window.applyRoleHeader();
  }

  function applyDeliveryStateFromServer(delState) {
    if (!delState) return;
    if (typeof delState.online === "boolean" && delState.online !== deliveryOnlineRef) {
      deliveryOnlineRef = delState.online;
      const btn = document.getElementById("delOnlinePillBtn");
      const txt = document.getElementById("delOnlineText");
      if (btn && txt) {
        txt.textContent = deliveryOnlineRef ? "Online" : "Offline";
        btn.style.background = deliveryOnlineRef ? "rgba(16, 185, 129, 0.16)" : "rgba(239, 68, 68, 0.18)";
        btn.style.color = deliveryOnlineRef ? "#6ee7b7" : "#fca5a5";
        btn.style.borderColor = deliveryOnlineRef ? "rgba(16, 185, 129, 0.45)" : "rgba(239, 68, 68, 0.45)";
      }
    }
    // Only remember the stage. Calling the Complete/Reset actions here re-ran them on the old demo
    // order #GK1025 on every page load after any delivery (stage 4).
    if (typeof delState.stage === "number") refDeliveryStage = delState.stage;
  }

  function hydrateState(data) {
    if (Array.isArray(data.dishes)) {
      dishes.splice(0, dishes.length, ...data.dishes);
    }
    if (Array.isArray(data.chefs) && data.chefs.length) {
      chefsList.splice(0, chefsList.length, ...data.chefs);
    }
    if (Array.isArray(data.promotions) && data.promotions.length) {
      festivalPromos.splice(0, festivalPromos.length, ...data.promotions);
    }
    if (Array.isArray(data.orders)) {
      orders.splice(0, orders.length, ...data.orders);
    }
    if (Array.isArray(data.cart)) {
      const hydratedCart = data.cart.map((c) => {
        const d = (typeof window.findDishById === "function" ? window.findDishById(c.id) : dishes.find((x) => String(x.id) === String(c.id)));
        return d
          ? {
              ...c,
              id: d.id,
              name: c.name || d.name,
              img: c.img || d.img || "/static/images/gck-logo.jpg",
              price: Number(c.price ?? d.price ?? 0),
              chef: c.chef || d.chef || "",
              chef_email: c.chef_email || d.chef_email || "",
              available: typeof window.isDishOrderable === "function" ? window.isDishOrderable(d) : Boolean(d.available),
              availableQty: typeof window.getEffectiveDishQty === "function" ? window.getEffectiveDishQty(d) : Number(d.availableQty ?? 15),
            }
          : c;
      });
      cart.splice(0, cart.length, ...hydratedCart);
    }
    if (Array.isArray(data.reviews)) {
      reviews.splice(0, reviews.length, ...data.reviews);
    }
    if (Array.isArray(data.chatMessages) && typeof chatMessages !== "undefined") {
      chatMessages.splice(0, chatMessages.length, ...data.chatMessages);
    }
    if (Array.isArray(data.conversations)) {
      window.conversationsList = data.conversations;
    } else if (!Array.isArray(window.conversationsList)) {
      window.conversationsList = [];
    }
    if (data.chatCustomerPeers && typeof data.chatCustomerPeers === "object") {
      window.chatCustomerPeers = data.chatCustomerPeers;
    } else {
      window.chatCustomerPeers = {};
    }
    if (Array.isArray(data.notifications)) {
      notifications.splice(0, notifications.length, ...data.notifications);
    }
    if (Array.isArray(data.wasteRecords)) {
      wasteRecords.splice(0, wasteRecords.length, ...data.wasteRecords);
    }
    if (data.currentMonth) {
      currentMonthName = data.currentMonth;
    }
    if (data.customerProfile) {
      customerProfileData = { ...customerProfileData, ...data.customerProfile };
    }
    if (data.chefProfile && typeof chefProfileData === "object") {
      chefProfileData = { ...chefProfileData, ...data.chefProfile };
    }
    if (data.sessionUser) {
      const userAvatar = data.sessionUser.profile_picture || data.sessionUser.profile_pic || "";
      customerProfileData.name = data.sessionUser.name || customerProfileData.name;
      customerProfileData.email = data.sessionUser.email || customerProfileData.email;
      customerProfileData.block = data.sessionUser.block || customerProfileData.block;
      customerProfileData.flat_no = data.sessionUser.flat_no || customerProfileData.flat_no;
      if (userAvatar) customerProfileData.profile_picture = userAvatar;
      const navAv = document.getElementById("navProfileAvatar");
      if (navAv && (customerProfileData.profile_picture || userAvatar)) {
        navAv.src = customerProfileData.profile_picture || userAvatar;
      }
      if (data.sessionUser.role === "chef" && typeof chefProfileData === "object") {
        chefProfileData.name = data.sessionUser.name || chefProfileData.name;
        chefProfileData.kitchen_name = data.sessionUser.kitchen_name || chefProfileData.kitchen_name;
        if (userAvatar) chefProfileData.profile_pic = userAvatar;
      }
      if (data.sessionUser.role === "delivery" && typeof deliveryProfileData === "object" && userAvatar) {
        deliveryProfileData.profile_picture = userAvatar;
        const delAv = document.getElementById("delHeaderAvatar");
        if (delAv) delAv.src = userAvatar;
      }
    }
    if (data.chefInsights) {
      chefInsightsData = data.chefInsights;
    }
    if (data.deliveryInsights && typeof deliveryInsightsData !== "undefined") {
      deliveryInsightsData = data.deliveryInsights;
    }
    if (data.deliveryState && typeof deliveryProfileData === "object") {
      deliveryProfileData.name = data.deliveryState.partnerName || deliveryProfileData.name;
      deliveryProfileData.phone = data.deliveryState.partnerPhone || deliveryProfileData.phone;
      deliveryProfileData.email = data.deliveryState.partnerEmail || deliveryProfileData.email;
      deliveryProfileData.vehicle = data.deliveryState.vehicle || deliveryProfileData.vehicle;
      if (data.deliveryState.partnerAvatar) {
        deliveryProfileData.profile_picture = data.deliveryState.partnerAvatar;
        const delAv = document.getElementById("delHeaderAvatar");
        if (delAv) delAv.src = data.deliveryState.partnerAvatar;
      }
    }
    if (data.calendarReport && typeof calendarReportState === "object") {
      const role = data.sessionUser && data.sessionUser.role;
      const targetScope = role === "admin" ? "admin" : (role === "delivery" ? "delivery" : "chef");
      calendarReportState[targetScope] = data.calendarReport;
      if (targetScope === "admin") calendarReportState.chef = data.calendarReport;
    }
    if (data.adminOverview) {
      adminOverviewData = data.adminOverview;
    }
    if (data.adminInsights) {
      adminInsightsData = data.adminInsights;
    }
    if (Array.isArray(data.chefSubscriptionPlans) && typeof chefSubPlans !== "undefined") {
      chefSubPlans = data.chefSubscriptionPlans;
    }
    if (Array.isArray(data.chefSubscriptions) && typeof chefSubHistory !== "undefined") {
      chefSubHistory = data.chefSubscriptions;
    }
    if (data.chefCurrentSubscription !== undefined && typeof chefCurrentSub !== "undefined") {
      chefCurrentSub = data.chefCurrentSubscription;
    }
    if (typeof data.walletBalance === "number") {
      walletBalance = data.walletBalance;
    }
    if (data.activeSubscription !== undefined) {
      activeSubscription = data.activeSubscription;
      const badge = document.getElementById("navSubBadge");
      const statusText = document.getElementById("activeSubStatusText");
      if (activeSubscription) {
        if (badge) badge.classList.remove("d-none");
        if (statusText) statusText.textContent = `Active: ${activeSubscription.name}`;
      } else {
        if (badge) badge.classList.add("d-none");
        if (statusText) statusText.textContent = "No Active Plan";
      }
    }
    if (data.analytics) {
      const revEl = document.getElementById("adminStatRev");
      const profEl = document.getElementById("adminStatProfit");
      const subsEl = document.getElementById("adminStatSubs");
      if (revEl && data.analytics.total_gross_revenue != null) {
        revEl.textContent = `₹${Number(data.analytics.total_gross_revenue).toLocaleString("en-IN")}`;
      }
      if (profEl && data.analytics.net_profit != null) {
        profEl.textContent = `₹${Number(data.analytics.net_profit).toLocaleString("en-IN")}`;
      }
      if (subsEl && data.analytics.active_subscriptions != null) {
        subsEl.textContent = String(data.analytics.active_subscriptions);
      }
    }
    if (data.deliveryState) {
      applyDeliveryStateFromServer(data.deliveryState);
    }
    if (typeof data.imageGenerationAvailable === "boolean") {
      window.__gckImageGenAvailable = data.imageGenerationAvailable;
    }
  }

  async function bootstrapFromBackend(restoreSessionView) {
    try {
      const data = await apiJson("/api/bootstrap", { method: "GET" });
      hydrateState(data);
      if (restoreSessionView && data.sessionUser && data.sessionUser.role) {
        applyRoleIsolationUI(data.sessionUser.role, data.sessionUser);
        document.getElementById("loginView").classList.add("d-none");
        const av = document.getElementById("appView");
        av.classList.remove("d-none");
        av.classList.add("d-flex");
        document.getElementById("gckFloatingChatRoot")?.classList.remove("d-none");
        openRoleHome();
      }
      renderAll();
    } catch (err) {
      console.warn("Bootstrap fallback active:", err.message);
    }
  }

  // Intercept Login Form with real Flask session authentication
  const loginForm = document.getElementById("mainLoginForm");
  if (loginForm) {
    loginForm.addEventListener(
      "submit",
      async function (e) {
        e.preventDefault();
        e.stopImmediatePropagation();

        const identifier = document.getElementById("loginEmail").value.trim();
        const flat_no = (document.getElementById("loginFlatNo")?.value || "").trim();
        const password = document.getElementById("loginPassword").value;
        const errEl = document.getElementById("loginErrorAlert");
        const submitBtn = document.getElementById("loginSubmitBtn");
        if (errEl) {
          errEl.classList.add("d-none");
          errEl.textContent = "";
        }
        if (submitBtn) submitBtn.disabled = true;
        const loginLabel = submitBtn ? submitBtn.textContent : "";
        if (submitBtn) submitBtn.textContent = "Signing in...";
        const slowNote = setTimeout(() => { if (submitBtn) submitBtn.textContent = "Waking up the server, please wait..."; }, 6000);

        try {
          const res = await apiJson("/api/auth/login", {
            method: "POST",
            // No role from the Login tab: the server signs in with the role stored on the account.
            body: JSON.stringify({
              role: "",
              username: identifier,
              email: identifier,
              flat_no,
              password,
            }),
          });
          // The server signs in with the account's own role, whichever tile was selected: follow it here too.
          selectedLoginRole = res.user.role;
          document.querySelectorAll(".login-nav-tab").forEach(b => b.classList.toggle("active", b.id === `roleTab-${res.user.role}`));
          updateAuthHeaderAndFields();
          applyRoleIsolationUI(res.user.role, res.user);
          await bootstrapFromBackend(false);
          document.getElementById("loginView").classList.add("d-none");
          const av = document.getElementById("appView");
          av.classList.remove("d-none");
          av.classList.add("d-flex");
          const chSel = document.getElementById("floatingChatChannelSelect");
          if (chSel) delete chSel.dataset.roleInit;
          document.getElementById("gckFloatingChatRoot")?.classList.remove("d-none");
          openRoleHome();
          renderAll();
          showToast(`Signed in as ${res.user.name} (${res.user.flat_no})`);
        } catch (err) {
          const msg = err.message || "Invalid credentials. Please try again.";
          if (errEl) {
            errEl.textContent = msg;
            errEl.classList.remove("d-none");
          }
          showToast(msg);
        } finally {
          clearTimeout(slowNote);
          if (submitBtn) { submitBtn.disabled = false; submitBtn.textContent = loginLabel; }
        }
      },
      true
    );
  }

  // Intercept Registration Form with real Flask + MongoDB user creation
  const registerForm = document.getElementById("mainRegisterForm");
  if (registerForm) {
    registerForm.addEventListener(
      "submit",
      async function (e) {
        e.preventDefault();
        e.stopImmediatePropagation();

        const name = document.getElementById("regName").value.trim();
        const email = document.getElementById("regEmail").value.trim();
        const block = document.getElementById("regBlock").value;
        const flat_no = document.getElementById("regFlatNo").value.trim();
        const kitchen_name = (document.getElementById("regKitchenName")?.value || "").trim();
        const password = document.getElementById("regPassword").value;
        const confirm_password = document.getElementById("regConfirmPassword").value;

        if (password !== confirm_password) {
          return showToast("Passwords do not match.");
        }

        try {
          const res = await apiJson("/api/auth/register", {
            method: "POST",
            body: JSON.stringify({
              role: selectedLoginRole,
              name,
              email,
              block,
              flat_no,
              kitchen_name,
              password,
              confirm_password,
            }),
          });
          registerForm.reset();
          applyRoleIsolationUI(res.user.role, res.user);
          await bootstrapFromBackend(false);
          document.getElementById("loginView").classList.add("d-none");
          const av = document.getElementById("appView");
          av.classList.remove("d-none");
          av.classList.add("d-flex");
          const chSel = document.getElementById("floatingChatChannelSelect");
          if (chSel) delete chSel.dataset.roleInit;
          document.getElementById("gckFloatingChatRoot")?.classList.remove("d-none");
          openRoleHome();
          renderAll();
          showToast(`Welcome ${res.user.name}! Account created & signed in.`);
        } catch (err) {
          showToast(err.message || "Registration failed");
        }
      },
      true
    );
  }

  // Intercept Add Dish Form: auto-generate realistic food image preview first, then confirm to publish
  const addDishForm = document.getElementById("addDishForm");
  if (addDishForm) {
    addDishForm.addEventListener(
      "submit",
      async function (e) {
        e.preventDefault();
        e.stopImmediatePropagation();

        const submitBtn = e.submitter;
        const publishFlag = submitBtn && submitBtn.dataset && submitBtn.dataset.publish === "false" ? false : true;
        const isConfirmedBtn = Boolean(submitBtn && submitBtn.dataset && submitBtn.dataset.confirm === "true");
        const name = document.getElementById("dishName").value.trim();
        const urlInputImg = (document.getElementById("dishImageUrlInput")?.value || "").trim();
        const selectedImg = currentChefAutoImg || urlInputImg;

        // Step 4-6: Auto-generate realistic food image preview on initial submit before publishing
        if (publishFlag && !isConfirmedBtn && window.__chefDishPreviewConfirmedForName !== name) {
          // Only auto-generate when the server has an AI image key; otherwise the call always failed (503).
          if (!selectedImg && typeof generateDishImageFromAI === "function" && window.__gckImageGenAvailable !== false) {
            await generateDishImageFromAI(false);
          }
          window.__chefDishPreviewConfirmedForName = name;
          const confirmBar = document.getElementById("chefPublishConfirmBar");
          if (confirmBar) confirmBar.classList.remove("d-none");
          showToast(currentChefAutoImg ? `Preview ready for "${name}"! Review image and click Confirm & Publish Dish.` : `Review "${name}" image options and confirm when ready to publish.`);
          return;
        }

        const description = (document.getElementById("dishDescription")?.value || "").trim();
        const qty = parseInt(document.getElementById("dishPreparedQty").value, 10) || 0;
        const maxDailyQty = Math.max(qty, parseInt(document.getElementById("dishMaxDailyQty")?.value || String(qty || 15), 10) || qty);
        const foodType = (document.getElementById("dishFoodType")?.value || "Normal").trim();
        const isHealthy = foodType.toLowerCase() === "healthy";
        const category = document.getElementById("dishCategory").value;
        const prepTime = (document.getElementById("dishPrepTime")?.value || "").trim();
        const ingredientsRaw = (document.getElementById("dishIngredients")?.value || "").trim();
        const ingredients = ingredientsRaw ? ingredientsRaw.split(",").map((s) => s.trim()).filter(Boolean) : [];
        const calVal = (document.getElementById("dishNutCalories")?.value || "").trim();
        const protVal = (document.getElementById("dishNutProtein")?.value || "").trim();
        const carbVal = (document.getElementById("dishNutCarbs")?.value || "").trim();
        const fibVal = (document.getElementById("dishNutFiber")?.value || "").trim();
        const fatVal = (document.getElementById("dishNutFat")?.value || "").trim();
        const nutrition = {};
        if (calVal) nutrition.calories = calVal;
        if (protVal) nutrition.protein = protVal;
        if (carbVal) nutrition.carbs = carbVal;
        if (fibVal) nutrition.fiber = fibVal;
        if (fatVal) nutrition.fat = fatVal;
        const benefitsRaw = (document.getElementById("dishHealthBenefits")?.value || "").trim();
        const healthBenefits = benefitsRaw ? benefitsRaw.split(/[\n,]+/).map((s) => s.trim()).filter(Boolean) : [];

        const dishPayload = {
          id: Date.now(),
          name,
          description,
          subtitle: description || "Homemade resident kitchen dish",
          category,
          food_type: isHealthy ? "Healthy" : "Normal",
          is_healthy: isHealthy,
          healthy_subcategory: isHealthy ? category : "",
          diet: document.getElementById("dishDiet").value,
          price: parseInt(document.getElementById("dishPrice").value, 10),
          availableQty: qty,
          maxDailyQty,
          published: publishFlag,
          prep_time: prepTime,
          ingredients,
          nutrition,
          protein_grams: protVal,
          health_benefits: healthBenefits,
          is_special: Boolean(document.getElementById("dishIsSpecial")?.checked),
          acceptPreorder: Boolean(document.getElementById("dishAcceptPreorder")?.checked),
          preorderLimit: parseInt(document.getElementById("dishPreorderLimit")?.value || "20", 10),
          rating: 0.0,
          img: currentChefAutoImg || urlInputImg,
        };

        try {
          const res = await apiJson("/api/sync", {
            method: "POST",
            body: JSON.stringify({ action: "publish_dish", dish: dishPayload }),
          });
          dishes.unshift(res.dish || dishPayload);
          window.__chefDishPreviewConfirmedForName = "";
          document.getElementById("chefPublishConfirmBar")?.classList.add("d-none");
          addDishForm.reset();
          if (typeof updateDishFormCategoryOptions === "function") updateDishFormCategoryOptions();
          if (typeof resetDishImagePreview === "function") resetDishImagePreview();
          renderAll();
          refreshChefInsightsLive();
          showToast(publishFlag ? `Published "${name}" to Customer Menu!` : `Saved "${name}" as Unpublished Draft.`);
        } catch (err) {
          showToast(err.message || "Failed to save dish");
        }
      },
      true
    );
  }

  // Save references to original functions before wrapping
  const origLogoutApp = window.logoutApp;
  const origAddToCart = window.addToCartAndGoCheckout;
  const origAddDetailedDishToCart = window.addDetailedDishToCart;
  const origReorderPreviousOrder = window.reorderPreviousOrder;
  const origCancelCustomerOrder = window.cancelCustomerOrder;
  const origChangeCartQty = window.changeCartQty;
  const origRemoveFromCart = window.removeFromCart;
  const origActivateSub = window.activateSubscription;
  const origUpdateOrderStatus = window.updateOrderStatus;
  const origToggleOnline = window.toggleDeliveryOnlineRef;
  origAdvanceDelivery = window.advanceRefDeliveryStage;
  origResetDelivery = window.resetRefDeliveryStage;
  const origAdjustDishStock = window.adjustDishStock;
  const origSetDishQtyZero = window.setDishQtyZero;
  const origToggleDishPreorder = window.toggleDishPreorder;
  const origSetChefAvailability = window.setChefAvailability;
  const origDeleteChefDish = window.deleteChefDish;
  const origMarkNotificationsRead = window.markNotificationsRead;
  const origChefDecisionOrder = window.chefDecisionOrder;
  const origSaveChefDishInline = window.saveChefDishInline;
  const origToggleDishAvailableFlag = window.toggleDishAvailableFlag;
  const origReplyToCustomerReview = window.replyToCustomerReview;
  const origSelectCalendarDate = window.selectCalendarDate;
  const origChangeCalendarMonth = window.changeCalendarMonth;
  const origRenderCalendarReportView = window.renderCalendarReportView;
  const origAcceptDeliveryOrder = window.acceptDeliveryOrder;
  const origPickupDeliveryOrder = window.pickupDeliveryOrder;
  const origCompleteDeliveryOrder = window.completeDeliveryOrder;
  const origSaveDeliveryCharges = window.saveDeliveryCharges;
  const origSendCustomerChat = window.sendCustomerChat;
  const origSendRoleChatMessage = window.sendRoleChatMessage;
  const origReservePlateFromCard = window.reservePlateFromCard;
  const origAddToCartOnly = window.addToCartOnly;
  const origSendFloatingChatMessage = window.sendFloatingChatMessage;

  let _liveSyncPending = false;
  window.refreshDishesAndOrdersLive = async function () {
    if (_liveSyncPending) return;
    _liveSyncPending = true;
    try {
      const dishRes = await apiJson("/api/dishes", { method: "GET" });
      if (Array.isArray(dishRes.dishes)) {
        dishes.splice(0, dishes.length, ...dishRes.dishes);
      }
      if (loggedInRole) {
        const ordRes = await apiJson("/api/orders", { method: "GET" }).catch(() => null);
        if (ordRes && Array.isArray(ordRes.orders)) {
          orders.splice(0, orders.length, ...ordRes.orders);
        }
      }
      renderCustomerMenu();
      renderCart();
      renderOrdersViews();
      if (loggedInRole === "chef") renderChefStudioPanels();
    } catch (_) {
    } finally {
      _liveSyncPending = false;
    }
  };

  async function refreshChefInsightsLive() {
    try {
      const ins = await apiJson("/api/chef/insights", { method: "GET" });
      chefInsightsData = ins;
      renderChefStudioPanels();
      renderCharts();
    } catch (_) {}
  }

  // Every 20 s the chef's "X left • Y in carts" numbers are refreshed from the server (own dishes only).
  async function refreshChefStockLive() {
    if (loggedInRole !== "chef" || document.hidden) return;
    try {
      const res = await apiJson("/api/chef/stock", { method: "GET" });
      (res.stock || []).forEach((s) => {
        const d = dishes.find((x) => String(x.id) === String(s.id));
        if (!d) return;
        d.availableQty = s.availableQty;
        d.reservedQty = s.reservedQty;
        if (typeof s.available === "boolean") d.available = s.available;
      });
      const inv = document.getElementById("chefInventoryList");
      if (inv && inv.contains(document.activeElement)) {
        // The chef is editing a price/qty field: only update the counts, so their typing is not wiped.
        (res.stock || []).forEach((s) => {
          const el = document.getElementById(`chefInCarts-${s.id}`);
          if (el) el.textContent = String(s.reservedQty || 0);
        });
      } else {
        renderChefStudioPanels();
      }
    } catch (_) {}
  }
  setInterval(refreshChefStockLive, 20000);

  // My Sales (chef). Only the newest answer is drawn, so quick taps never show an older day.
  let chefSalesAsk = 0;
  window.loadChefSales = async function (quiet) {
    if (sessionRole !== "chef") return;
    const ask = ++chefSalesAsk;
    const q = new URLSearchParams(chefSalesView).toString();
    const pane = document.getElementById("chef-sales-pane");
    if (!quiet) pane?.classList.add("cs-loading");
    try {
      const res = await apiJson(`/api/chef/sales?${q}`, { method: "GET" });
      if (ask !== chefSalesAsk || sessionRole !== "chef") return;
      chefSalesReport = res;
      renderChefSales();
    } catch (err) {
      if (!quiet) showToast(err.message || "Could not load your sales");
    } finally {
      if (ask === chefSalesAsk) pane?.classList.remove("cs-loading");
    }
  };
  setInterval(() => {
    if (sessionRole === "chef" && !document.hidden && document.getElementById("chef-sales-pane")?.classList.contains("active")) window.loadChefSales(true);
  }, 20000);

  // Redraws lists without losing what somebody is typing in them (an OTP, an ETA, a price, a review).
  function keepTyping(redraw) {
    const root = document.getElementById("appView");
    const active = document.activeElement;
    const caret = active && root?.contains(active) && active.id ? { id: active.id, at: active.type === "number" ? null : active.selectionStart } : null;
    const typed = root ? [...root.querySelectorAll("input[id]:not([type=checkbox]):not([type=radio]):not([type=file])")].filter((el) => el.value !== el.defaultValue) : [];
    redraw();
    typed.forEach((old) => {
      const el = document.getElementById(old.id);
      if (el && el !== old) el.value = old.value;
    });
    const el = caret && document.getElementById(caret.id);
    if (el && el !== active) {
      el.focus({ preventScroll: true });
      if (typeof caret.at === "number" && el.setSelectionRange) el.setSelectionRange(caret.at, caret.at);
    }
  }

  // A rider hears about a packed order and a chef about a new one the moment it appears.
  function announceOrders(before) {
    const was = new Map(before.map((o) => [o.id, o]));
    const packed = (o) => ["Packing", "Food Ready for Delivery"].includes(o.status) && !String(o.deliveryPartnerEmail || "").trim();
    orders.forEach((o) => {
      const old = was.get(o.id);
      if (sessionRole === "delivery" && packed(o) && !(old && packed(old))) showToast(`New pickup: ${o.id} from ${o.chefName || "a kitchen"}. Tap Accept Delivery.`);
      else if (sessionRole === "delivery" && old && old.status === "Packing" && o.status === "Food Ready for Delivery") showToast(`${o.id} is ready. Collect it from ${o.chefName || "the kitchen"}.`);
      else if (sessionRole === "chef" && !old && o.status === "Order Placed") showToast(`New order ${o.id}: ${o.itemsSummary || ""}`);
    });
  }

  // The notification bell and the orders follow what the other people did (no reload needed), also while this
  // person is typing: an open chat used to stop every update.
  let orderPollBusy = false;
  async function refreshNotificationsAndOrdersLive() {
    if (!sessionRole || document.hidden || orderPollBusy) return;
    const role = sessionRole;
    orderPollBusy = true;
    try {
      const [n, o] = await Promise.all([
        apiJson("/api/notifications", { method: "GET" }).catch(() => ({})),
        apiJson("/api/orders", { method: "GET" }),
      ]);
      if (role !== sessionRole) return;
      if (Array.isArray(n.notifications)) {
        notifications.splice(0, notifications.length, ...n.notifications);
        renderNotificationsModal();
      }
      if (!Array.isArray(o.orders) || JSON.stringify(o.orders) === JSON.stringify(orders)) return;
      const before = orders.slice();
      orders.splice(0, orders.length, ...o.orders);
      keepTyping(() => {
        renderOrdersViews();
        if (sessionRole === "delivery" || sessionRole === "admin") renderDeliveryKpis();
        if (activeCustomerPage === "tracking" && (sessionRole === "customer" || sessionRole === "admin")) renderTrackingPage();
      });
      announceOrders(before);
    } catch (_) {
    } finally {
      orderPollBusy = false;
    }
  }
  // Every 10 s for chefs and riders, who have to act; every 20 s for customers and the admin.
  let orderTick = 0;
  setInterval(() => {
    orderTick += 1;
    if (orderTick % 2 === 0 || sessionRole === "delivery" || sessionRole === "chef") refreshNotificationsAndOrdersLive();
  }, 10000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshNotificationsAndOrdersLive(); });

  async function refreshDeliveryInsightsLive() {
    try {
      const ins = await apiJson("/api/delivery/insights", { method: "GET" });
      if (typeof deliveryInsightsData !== "undefined") deliveryInsightsData = ins;
      renderDeliveryKpis();
      renderCharts();
    } catch (_) {}
  }

  async function fetchAndRenderCalendar(scope) {
    const prefix = scope === "admin" ? "admin" : (scope === "delivery" ? "delivery" : "chef");
    // renderAll() draws every role's panels, so only ask the server for the calendar this session may see
    // (admin: all; chef: chef; delivery: delivery). Otherwise it answered 401/403 on every page load.
    if (sessionRole !== "admin" && sessionRole !== prefix) {
      if (origRenderCalendarReportView) origRenderCalendarReportView(scope);
      return;
    }
    try {
      const rep = await apiJson(
        `/api/reports/calendar?month=${encodeURIComponent(activeCalendarMonth)}&date=${encodeURIComponent(activeCalendarDate)}&scope=${encodeURIComponent(prefix)}`,
        { method: "GET" }
      );
      if (typeof calendarReportState === "object") {
        calendarReportState[prefix] = rep;
      }
    } catch (_) {}
    if (origRenderCalendarReportView) origRenderCalendarReportView(scope);
  }

  window.logoutApp = async function () {
    sessionRole = "";
    try {
      await apiJson("/api/auth/logout", { method: "POST" });
    } catch (_) {}
    origLogoutApp();
    // A Home Chef's session only holds their own kitchen's dishes, so the public page then showed
    // "22 Dishes" instead of the whole menu. Reload the public (published) menu after signing out.
    try {
      const res = await apiJson("/api/dishes", { method: "GET" });
      if (Array.isArray(res.dishes)) {
        dishes.splice(0, dishes.length, ...res.dishes);
        renderLandingPreview();
      }
    } catch (_) {}
  };

  window.syncCartToBackend = async function () {
    if (loggedInRole !== "customer" && loggedInRole !== "admin") return;
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "update_cart", cart }),
      });
    } catch (_) {}
  };

  if (origReservePlateFromCard) {
    window.reservePlateFromCard = async function (dishId, scope) {
      origReservePlateFromCard(dishId, scope);
      await window.syncCartToBackend();
    };
  }

  if (origAddToCartOnly) {
    window.addToCartOnly = async function (dishId) {
      origAddToCartOnly(dishId);
      await window.syncCartToBackend();
    };
  }

  window.addToCartAndGoCheckout = async function (id) {
    origAddToCart(id);
    await window.syncCartToBackend();
  };

  window.addDetailedDishToCart = async function (dishId) {
    origAddDetailedDishToCart(dishId);
    await window.syncCartToBackend();
  };

  window.applyManualPromoCode = async function () {
    const code = (document.getElementById("manualPromoInput")?.value || "").trim().toUpperCase();
    if (!code) return;
    try {
      const res = await apiJson("/api/promotions/validate", {
        method: "POST",
        body: JSON.stringify({ code }),
      });
      appliedPromo = res.promotion;
      renderCart();
      showToast(`Applied ${appliedPromo.code} (${appliedPromo.discount}% OFF)!`);
    } catch (err) {
      showToast(err.message || `Coupon "${code}" is invalid or expired.`);
    }
  };

  window.cancelCustomerOrder = async function (orderId) {
    try {
      const res = await apiJson(`/api/orders/${encodeURIComponent(orderId)}/cancel`, { method: "POST" });
      if (res && typeof res.walletBalance === "number") walletBalance = res.walletBalance;
      if (res && res.order) {
        const idx = orders.findIndex((x) => x.id === orderId);
        if (idx !== -1) orders[idx] = { ...orders[idx], ...res.order };
      }
      origCancelCustomerOrder(orderId);
    } catch (err) {
      showToast(err.message || "Could not cancel order");
    }
  };

  window.refreshLiveTracking = async function () {
    try {
      const res = await apiJson("/api/orders", { method: "GET" });
      if (Array.isArray(res.orders)) {
        orders.splice(0, orders.length, ...res.orders);
      }
    } catch (_) {}
    renderTrackingPage();
    showToast("Live tracking updated from Home Chef & Delivery Partner!");
  };

  const profileForm = document.getElementById("customerProfileForm");
  if (profileForm) {
    profileForm.addEventListener(
      "submit",
      async function (e) {
        e.preventDefault();
        e.stopImmediatePropagation();
        // Phone, block, flat and address are hidden (left empty) on this form: send them only when filled,
        // otherwise every profile save erased the saved phone number.
        const optional = (id) => (document.getElementById(id)?.value || "").trim() || undefined;
        const payload = {
          name: document.getElementById("profNameInput").value.trim(),
          phone: optional("profPhoneInput"),
          block: optional("profBlockInput"),
          flat_no: optional("profFlatInput"),
          saved_address: optional("profAddressInput"),
          profile_picture: (document.getElementById("profAvatarUrlInput")?.value || customerProfileData.profile_picture || "").trim(),
          diet_preference: document.getElementById("profDietPrefInput")?.value || "Veg & Non-Veg",
          spice_preference: document.getElementById("profSpicePrefInput")?.value || "Medium",
          delivery_notes: (document.getElementById("profDeliveryNotesInput")?.value || "").trim(),
          whatsapp_number: (document.getElementById("profWhatsappInput")?.value || "").trim(),
          whatsapp_enabled: Boolean(document.getElementById("profWhatsappEnabled")?.checked),
        };
        try {
          const res = await apiJson("/api/customer/profile", {
            method: "PATCH",
            body: JSON.stringify(payload),
          });
          const sent = Object.fromEntries(Object.entries(payload).filter(([, v]) => v !== undefined));
          customerProfileData = { ...customerProfileData, ...sent, ...(res.profile || {}) };
          if (typeof res.walletBalance === "number") walletBalance = res.walletBalance;
          renderProfilePage();
          renderCart();
          showToast("Customer profile saved to MongoDB!");
        } catch (err) {
          showToast(err.message || "Profile save failed");
        }
      },
      true
    );
  }

  window.topUpCustomerWallet = async function (amount) {
    const addAmt = Math.max(0, parseInt(amount || 0, 10));
    if (!addAmt) return;
    try {
      const res = await apiJson("/api/customer/profile", {
        method: "PATCH",
        body: JSON.stringify({ wallet_topup: addAmt }),
      });
      if (typeof res.walletBalance === "number") walletBalance = res.walletBalance;
      if (res.profile) customerProfileData = { ...customerProfileData, ...res.profile };
      renderProfilePage();
      renderCart();
      showToast(`₹${addAmt} added to your Resident Wallet!`);
    } catch (err) {
      showToast(err.message || "Wallet top-up failed");
    }
  };

  window.reorderPreviousOrder = async function (orderId) {
    origReorderPreviousOrder(orderId);
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "update_cart", cart }),
      });
    } catch (_) {}
  };

  window.changeCartQty = async function (id, delta) {
    origChangeCartQty(id, delta);
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "update_cart", cart }),
      });
    } catch (_) {}
  };

  window.removeFromCart = async function (id) {
    origRemoveFromCart(id);
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "update_cart", cart }),
      });
    } catch (_) {}
  };

  window.submitOrderReview = async function (orderId) {
    const ratingVal = document.getElementById(`rate-${orderId}`)?.value;
    const qualityVal = document.getElementById(`rateQuality-${orderId}`)?.value || ratingVal;
    const tasteVal = document.getElementById(`rateTaste-${orderId}`)?.value || ratingVal;
    const pkgVal = document.getElementById(`ratePkg-${orderId}`)?.value || ratingVal;
    const comment = (document.getElementById(`rev-${orderId}`)?.value || "").trim();

    const delRateEl = document.getElementById(`rateDelivery-${orderId}`);
    const delBehEl = document.getElementById(`rateDelBehaviour-${orderId}`);
    const delPkgEl = document.getElementById(`rateDelPkg-${orderId}`);
    const deliveryComment = (document.getElementById(`revDelivery-${orderId}`)?.value || "").trim();

    // Stars are enough; a comment is optional, but a comment alone needs its star rating.
    if (comment && !ratingVal) return showToast("Please choose a food rating (1 to 5) too.");
    if (deliveryComment && !delRateEl?.value) return showToast("Please choose a delivery rating (1 to 5) too.");
    const hasFood = Boolean(ratingVal);
    const hasDel = Boolean(delRateEl?.value);
    if (!hasFood && !hasDel) {
      return showToast("Please choose a food rating or a delivery rating first.");
    }

    const orderObj = orders.find((x) => x.id === orderId);
    const payload = {
      action: "submit_review",
      orderId,
      dishName: orderObj?.itemsSummary || "",
      chefName: orderObj?.chefName || "",
      deliveryPartner: orderObj?.deliveryPartner || "",
      deliveryPartnerEmail: orderObj?.deliveryPartnerEmail || "",
      rating: hasFood ? parseFloat(ratingVal || "5") : undefined,
      foodQualityRating: hasFood ? parseFloat(qualityVal || "5") : undefined,
      tasteRating: hasFood ? parseFloat(tasteVal || "5") : undefined,
      packagingRating: hasFood ? parseFloat(pkgVal || "5") : undefined,
      comment,
      deliveryRating: hasDel ? parseFloat(delRateEl?.value || "5") : undefined,
      deliveryBehaviourRating: hasDel ? parseFloat(delBehEl?.value || delRateEl?.value || "5") : undefined,
      deliveryPackagingRating: hasDel ? parseFloat(delPkgEl?.value || delRateEl?.value || "5") : undefined,
      deliveryComment,
    };

    try {
      const res = await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      if (orderObj) {
        if (hasFood) {
          orderObj.reviewed = true;
          orderObj.customerRating = payload.rating;
        }
        if (hasDel) {
          orderObj.delivery_reviewed = true;
          orderObj.delivery_rating = payload.deliveryRating;
        }
      }
      if (res.review) reviews.unshift(res.review);
      renderOrdersViews();  // not renderAll(): that can leave the My Orders page
      showToast(`Thank you! Feedback submitted cleanly for ${orderId}.`);
    } catch (err) {
      showToast(err.message || "Could not submit review");
    }
  };

  window.adjustDishStock = async function (dishId, delta) {
    origAdjustDishStock(dishId, delta);
    const d = dishes.find((x) => x.id === dishId);
    if (!d) return;
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({
          action: "update_dish_stock",
          dishId,
          availableQty: d.availableQty,
          acceptPreorder: Boolean(d.acceptPreorder),
        }),
      });
    } catch (err) {
      showToast(err.message);
    }
  };

  window.toggleDishPublish = async function (dishId) {
    const d = dishes.find((x) => x.id === dishId);
    if (!d) return;
    const nextPub = d.published === false ? true : false;
    d.published = nextPub;
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({
          action: "update_dish_stock",
          dishId,
          availableQty: d.availableQty,
          acceptPreorder: Boolean(d.acceptPreorder),
          published: nextPub,
        }),
      });
      renderAll();
      refreshChefInsightsLive();
      showToast(nextPub ? `"${d.name}" published to Customer Menu.` : `"${d.name}" unpublished and hidden from Customer Menu.`);
    } catch (err) {
      showToast(err.message || "Failed to update publish status");
    }
  };

  window.setDishQtyZero = async function (dishId) {
    origSetDishQtyZero(dishId);
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({
          action: "update_dish_stock",
          dishId,
          availableQty: 0,
          acceptPreorder: false,
        }),
      });
      refreshChefInsightsLive();
    } catch (err) {
      showToast(err.message);
    }
  };

  window.toggleDishPreorder = async function (dishId) {
    origToggleDishPreorder(dishId);
    const d = dishes.find((x) => x.id === dishId);
    if (!d) return;
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({
          action: "update_dish_stock",
          dishId,
          availableQty: d.availableQty,
          acceptPreorder: Boolean(d.acceptPreorder),
        }),
      });
    } catch (err) {
      showToast(err.message);
    }
  };

  window.setChefAvailability = async function (statusVal) {
    origSetChefAvailability(statusVal);
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "update_chef_availability", status: statusVal }),
      });
    } catch (err) {
      showToast(err.message);
    }
  };

  const bulkForm = document.getElementById("bulkOrderForm");
  if (bulkForm) {
    bulkForm.addEventListener(
      "submit",
      async function (e) {
        e.preventDefault();
        e.stopImmediatePropagation();
        if (placingOrder) return;
        const dishId = parseInt(document.getElementById("bulkDishSelect").value, 10);
        const qty = Math.max(10, parseInt(document.getElementById("bulkQtyInput").value, 10));
        const eventDate = document.getElementById("bulkEventDate").value;
        const method = document.getElementById("bulkPaymentMethod").value;
        const d = dishes.find((x) => x.id === dishId) || dishes[0];
        const total = Math.round(d.price * qty * 0.90);
        const orderPayload = {
          id: `#BLK${1030 + orders.length}`,
          checkout_key: checkoutKey(["bulk", d.id, qty, eventDate, method]),
          chefName: d.chef,
          pickupFlat: d.flat,
          itemsSummary: `${qty}x ${d.name} (Bulk Event: ${eventDate})`,
          items: [{ id: d.id, name: d.name, qty, price: d.price }],
          order_type: "bulk",
          event_date: eventDate,
          total,
          paymentMethod: method,
          paymentStatus: method === "COD" ? "Cash on Delivery" : `Paid via ${method}`,
          status: "Order Placed",
        };
        try {
          const res = await sendOrderOnce(e.submitter, { action: "place_order", order: orderPayload, cart: [] });
          if (typeof res.walletBalance === "number") walletBalance = res.walletBalance;
          const savedBulk = res.order || orderPayload;
          orders.unshift(savedBulk);
          renderAll();
          // There is no "tab-cust-orders" element: new bootstrap.Tab(null) threw, so a saved order showed an error toast.
          navigateCustomerPage("orders");
          showToast(`Bulk Order ${savedBulk.id} saved!`);
        } catch (err) {
          showToast(err.message || "Bulk order failed");
        }
      },
      true
    );
  }

  window.deleteChefDish = async function (dishId) {
    origDeleteChefDish(dishId);
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "delete_dish", dishId }),
      });
      refreshChefInsightsLive();
    } catch (err) {
      showToast(err.message);
    }
  };

  const chefProfileFormEl = document.getElementById("chefProfileForm");
  if (chefProfileFormEl) {
    chefProfileFormEl.addEventListener(
      "submit",
      async function (e) {
        e.preventDefault();
        e.stopImmediatePropagation();
        const urlVal = (document.getElementById("chefProfPicUrlInput")?.value || "").trim();
        const payload = {
          name: document.getElementById("chefProfNameInput").value.trim(),
          kitchen_name: document.getElementById("chefProfKitchenInput").value.trim(),
          specialty: document.getElementById("chefProfSpecialtyInput").value.trim(),
          bio: document.getElementById("chefProfBioInput").value.trim(),
          profile_pic: urlVal || (chefProfileData && chefProfileData.profile_pic) || "",
          whatsapp_number: (document.getElementById("chefProfWhatsappInput")?.value || "").trim(),
          whatsapp_enabled: Boolean(document.getElementById("chefProfWhatsappEnabled")?.checked),
        };
        try {
          const res = await apiJson("/api/chef/profile", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          if (res.chef && typeof chefProfileData === "object") {
            chefProfileData = { ...chefProfileData, ...res.chef };
          }
          if (typeof renderChefProfileCard === "function") renderChefProfileCard();
          showToast("Home Chef profile saved to database!");
        } catch (err) {
          showToast(err.message || "Could not save chef profile");
        }
      },
      true
    );
  }

  // "WhatsApp Chef" / "WhatsApp Customer": the server decides whether contact is allowed and builds the wa.me link
  // (numbers are never sent to the page otherwise). A refusal is shown as a toast.
  window.openOrderWhatsApp = async function (orderId, chefEmail) {
    try {
      const q = chefEmail ? `?chef=${encodeURIComponent(chefEmail)}` : "";
      const res = await apiJson(`/api/orders/${encodeURIComponent(orderId)}/whatsapp${q}`, { method: "GET" });
      if (res && res.link) window.open(res.link, "_blank", "noopener");
    } catch (err) {
      showToast(err.message || "WhatsApp contact is not available for this order.");
    }
  };

  window.chefDecisionOrder = async function (orderId, decision) {
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "chef_order_decision", orderId, decision }),
      });
      if (origChefDecisionOrder) origChefDecisionOrder(orderId, decision);
      refreshChefInsightsLive();
    } catch (err) {
      showToast(err.message || "Could not update order decision");
    }
  };

  window.saveChefDishInline = async function (dishId) {
    if (origSaveChefDishInline) origSaveChefDishInline(dishId);
    const d = dishes.find((x) => x.id === dishId);
    if (!d) return;
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({
          action: "update_dish_stock",
          dishId,
          price: d.price,
          availableQty: d.availableQty,
          maxDailyQty: d.maxDailyQty,
          available: Boolean(d.available),
          acceptPreorder: Boolean(d.acceptPreorder),
        }),
      });
      refreshChefInsightsLive();
    } catch (err) {
      showToast(err.message || "Could not save dish updates");
    }
  };

  window.toggleDishAvailableFlag = async function (dishId) {
    if (origToggleDishAvailableFlag) origToggleDishAvailableFlag(dishId);
    const d = typeof window.findDishById === "function" ? window.findDishById(dishId) : dishes.find((x) => String(x.id) === String(dishId));
    if (!d) return;
    try {
      const res = await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({
          action: "update_dish_stock",
          dishId: d.id,
          dishName: d.name,
          availableQty: d.availableQty,
          maxDailyQty: d.maxDailyQty,
          available: Boolean(d.available),
          acceptPreorder: Boolean(d.acceptPreorder),
        }),
      });
      if (res && res.dish) {
        const idx = dishes.findIndex((x) => String(x.id) === String(res.dish.id));
        if (idx !== -1) dishes[idx] = res.dish;
      }
      renderAll();
      refreshChefInsightsLive();
    } catch (err) {
      showToast(err.message || "Could not toggle availability");
    }
  };

  window.replyToCustomerReview = async function (orderId) {
    const inputEl = document.getElementById(`chefReplyInput-${orderId}`);
    const replyText = (inputEl?.value || "").trim();
    if (!replyText) return showToast("Please write a reply first.");
    if (origReplyToCustomerReview) origReplyToCustomerReview(orderId);
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "reply_review", orderId, reply: replyText }),
      });
    } catch (err) {
      showToast(err.message || "Could not save reply");
    }
  };

  window.renderCalendarReportView = function (scope) {
    if (origRenderCalendarReportView) origRenderCalendarReportView(scope);
    fetchAndRenderCalendar(scope);
  };

  window.selectCalendarDate = function (scope, dateStr) {
    if (origSelectCalendarDate) origSelectCalendarDate(scope, dateStr);
    fetchAndRenderCalendar(scope);
  };

  window.changeCalendarMonth = function (scope, delta) {
    if (origChangeCalendarMonth) origChangeCalendarMonth(scope, delta);
    fetchAndRenderCalendar(scope);
  };

  window.refreshConversationsLive = async function () {
    try {
      const data = await apiJson("/api/conversations", { method: "GET" });
      if (Array.isArray(data.conversations)) {
        window.conversationsList = data.conversations;
        renderFloatingChatMessages();
        renderRoleChatPanels();
      }
    } catch (_) {}
  };

  window.acceptDeliveryOrder = async function (orderId) {
    // Server first: accepting assigns the rider and keeps the kitchen status (Packing / Ready).
    try {
      const res = await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "delivery_accept_order", orderId }),
      });
      const idx = orders.findIndex((x) => x.id === orderId);
      if (idx !== -1 && res.order) orders[idx] = res.order;
      await window.refreshConversationsLive();
      renderAll();
      refreshDeliveryInsightsLive();
      showToast(`Accepted delivery assignment for ${orderId}!`);
    } catch (err) {
      showToast(err.message || "Could not accept delivery");
    }
  };

  // "Confirm Pickup": the rider types the chef's pickup OTP; only the server can check it.
  window.pickupDeliveryOrder = async function (orderId) {
    const etaInp = (document.getElementById(`delEtaInput-${orderId}`)?.value || "").trim();
    const code = (document.getElementById(`delPickupOtpInput-${orderId}`)?.value || "").trim();
    if (!code) return showToast("Ask the Home Chef for the 4-digit pickup OTP.");
    try {
      const res = await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "verify_pickup_otp", orderId, otp: code, etaTime: etaInp || undefined }),
      });
      const idx = orders.findIndex((x) => x.id === orderId);
      if (idx !== -1 && res.order) orders[idx] = res.order;
      await window.refreshConversationsLive();
      renderAll();
      refreshDeliveryInsightsLive();
      showToast(`Pickup confirmed for ${orderId}! ETA: ${res.estimated_delivery_time || ""}`);
    } catch (err) {
      showToast(err.message || "Could not confirm pickup");
    }
  };

  window.completeDeliveryOrder = async function (orderId) {
    // Delivery always needs the resident's OTP. Use the OTP typed in the
    // "Verify OTP & Mark Delivered" panel when it is for this order; otherwise point the partner there.
    const otpSel = document.getElementById("delOtpOrderSelect");
    const otpInp = document.getElementById("delOtpInput");
    const otp = otpSel && otpSel.value === orderId ? (otpInp?.value || "").trim() : "";
    if (!otp) {
      if (otpSel) {
        if (![...otpSel.options].some((op) => op.value === orderId)) {
          const op = document.createElement("option");
          op.value = orderId;
          op.textContent = orderId;
          otpSel.appendChild(op);
        }
        otpSel.value = orderId;
      }
      if (otpInp) {
        otpInp.scrollIntoView({ behavior: "smooth", block: "center" });
        otpInp.focus();
      }
      return showToast(`Ask the resident for the 4-digit OTP for ${orderId}, then press Verify OTP & Mark Delivered.`);
    }
    try {
      const res = await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "delivery_mark_delivered", orderId, otp }),
      });
      if (origCompleteDeliveryOrder) origCompleteDeliveryOrder(orderId);
      const idx = orders.findIndex((x) => x.id === orderId);
      if (idx !== -1 && res.order) orders[idx] = res.order;
      if (otpInp) otpInp.value = "";
      renderAll();
      refreshDeliveryInsightsLive();
    } catch (err) {
      showToast(err.message || "Could not complete delivery");
    }
  };

  window.saveDeliveryCharges = async function (orderId) {
    const chg = Math.max(0, parseInt(document.getElementById(`delChgEdit-${orderId}`)?.value || "25", 10));
    const pct = Math.min(100, Math.max(0, parseInt(document.getElementById(`delPctEdit-${orderId}`)?.value || "80", 10)));
    if (origSaveDeliveryCharges) origSaveDeliveryCharges(orderId);
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({
          action: "delivery_update_charges",
          orderId,
          deliveryCharge: chg,
          commissionPct: pct,
        }),
      });
      refreshDeliveryInsightsLive();
    } catch (err) {
      showToast(err.message || "Could not save delivery charges");
    }
  };

  // ---------------------------------------------------------------- chat: sending and receiving
  let chatSending = 0;      // messages on their way to the server
  let chatVersion = 0;      // changes with every send, so an older answer never overwrites a newer list
  let chatPollBusy = false;
  let chatTick = 0;

  function isDoneOrder(o) {
    return ["Order Delivered", "Delivered", "Cancelled", "Rejected by Home Chef"].includes(o.status);
  }

  // "General" has no receiver of its own for riders (and none for a chef or rider who writes first),
  // so use the current order with that person, if there is one.
  function chatOrderFor(orderId, channel, custEmail) {
    if (orderId && orderId !== "GENERAL") return orderId;
    const me = String(customerProfileData?.email || "").toLowerCase();
    const cust = String(custEmail || "").toLowerCase();
    if (sessionRole === "customer" && channel !== "customer_delivery") return "GENERAL";
    const fits = orders.filter((o) => {
      const rider = String(o.deliveryPartnerEmail || "").toLowerCase();
      if (channel !== "customer_chef" && !rider) return false;
      if (sessionRole === "delivery" && rider !== me) return false;
      if (sessionRole !== "customer" && channel !== "delivery_chef" && String(o.customerEmail || "").toLowerCase() !== cust) return false;
      return true;
    });
    return (fits.find((o) => !isDoneOrder(o)) || fits[0] || { id: "GENERAL" }).id;
  }

  function renderChatViews() {
    renderFloatingChatMessages();
    renderRoleChatPanels();
    renderTrackingChats();
    const inbox = document.getElementById("adminSupportChatInbox");
    const replying = inbox && [...inbox.querySelectorAll("input")].some((i) => i.value || i === document.activeElement);
    if (sessionRole === "admin" && !replying) renderAdminSupportInbox();
  }

  // Shows the message at once, then swaps it for the saved one. If saving fails it is taken back
  // and the text returns to the box, so nobody believes a lost message was sent.
  async function deliverChatMessage(showLocal, payload, inputId, txt) {
    const before = chatMessages.length;
    chatSending += 1;
    showLocal();
    const local = chatMessages.length > before ? chatMessages[chatMessages.length - 1] : null;
    const dropLocal = () => {
      const i = local ? chatMessages.indexOf(local) : -1;
      if (i >= 0) chatMessages.splice(i, 1);
    };
    try {
      const res = await apiJson("/api/sync", { method: "POST", body: JSON.stringify(payload) });
      dropLocal();
      if (res.chatMessage && !chatMessages.some((m) => m._id && m._id === res.chatMessage._id)) chatMessages.push(res.chatMessage);
      if (res.conversation && Array.isArray(window.conversationsList)) {
        const idx = window.conversationsList.findIndex((c) => c.conversation_id === res.conversation.conversation_id);
        if (idx >= 0) window.conversationsList[idx] = res.conversation;
        else window.conversationsList.unshift(res.conversation);
      }
      if (!floatingChatOpen) showToast("Message sent!");
    } catch (err) {
      dropLocal();
      const inp = document.getElementById(inputId);
      if (inp && !inp.value) inp.value = txt;
      showToast(err.message || "Message not sent. Please try again.");
    } finally {
      chatSending -= 1;
      chatVersion += 1;
      renderChatViews();
    }
  }

  // The chat panel on the chef / delivery page follows the newest message, unless a reply is being typed there.
  function pointRolePanelAt(m) {
    const [custId, inputId, channelId] = sessionRole === "chef"
      ? ["chefChatCustomerSelect", "chefChatInput", "chefChatChannelSelect"]
      : ["delChatCustomerSelect", "delChatInput", "delChatChannelSelect"];
    const inp = document.getElementById(inputId);
    const cust = String(m.customer_email || "").toLowerCase();
    if (!inp || inp.value || inp === document.activeElement || !cust) return;
    renderRoleChatPanels(); // a first-time writer is added to the list before being selected
    const sel = document.getElementById(custId);
    const ch = document.getElementById(channelId);
    if (ch) ch.value = m.channel;
    if (sel && [...sel.options].some((op) => op.value === cust)) sel.value = cust;
  }

  function isChatOnScreen() {
    return ["floatingChatMessages", "custChefChatList", "chefChatMessagesList", "delChatMessagesList", "adminSupportChatInbox"]
      .some((id) => (document.getElementById(id)?.getClientRects().length || 0) > 0);
  }

  // Messages from other people used to appear only after a page reload.
  async function refreshChatLive() {
    if (!sessionRole || document.hidden || chatPollBusy || chatSending) return;
    const version = chatVersion;
    const role = sessionRole;
    chatPollBusy = true;
    try {
      const res = await apiJson("/api/chat/messages", { method: "GET" });
      if (!Array.isArray(res.messages) || chatSending || version !== chatVersion || role !== sessionRole) return;
      const known = new Set(chatMessages.map((m) => m._id));
      const incoming = res.messages.filter((m) => !known.has(m._id) && m.sender_role !== role);
      if (res.messages.length === chatMessages.length && res.messages.every((m) => known.has(m._id))) return;
      chatMessages.splice(0, chatMessages.length, ...res.messages);
      if (incoming.length) {
        const last = incoming[incoming.length - 1];
        window.setFloatingChatDisplayCleared(false);
        pointRolePanelAt(last);
        // With the chat box open the message shows there; a toast would cover its Send button.
        if (!floatingChatOpen) showToast(`New message from ${last.sender_name || "a resident"}`);
      }
      renderChatViews();
    } catch (_) {
    } finally {
      chatPollBusy = false;
    }
  }
  // Every 5 s while a chat is on screen, otherwise every 10 s.
  setInterval(() => {
    chatTick += 1;
    if (chatTick % 2 === 0 || isChatOnScreen()) refreshChatLive();
  }, 5000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refreshChatLive(); });

  window.sendCustomerChat = async function (orderId, channel, inputId) {
    const inp = document.getElementById(inputId);
    const txt = (inp?.value || "").trim();
    if (!txt) return showToast("Please type a message.");
    const ordObj = orders.find((x) => x.id === orderId);
    const chefObj = ordObj && Array.isArray(chefsList)
      ? chefsList.find((c) => c.kitchen_name === ordObj.chefName || c.name === ordObj.chefName)
      : null;
    const chefEmailVal = (chefObj && chefObj.email) || "";
    const chefNameVal = (ordObj && ordObj.chefName) || (chefObj && (chefObj.kitchen_name || chefObj.name)) || "";
    await deliverChatMessage(() => { if (origSendCustomerChat) origSendCustomerChat(orderId, channel, inputId); }, {
      action: "send_chat_message",
      orderId: orderId || "GENERAL",
      channel,
      message: txt,
      customerEmail: customerProfileData?.email || "",
      recipientEmail: channel === "customer_chef" && chefEmailVal ? chefEmailVal : (customerProfileData?.email || ""),
      chefEmail: chefEmailVal,
      chefName: chefNameVal,
    }, inputId, txt);
  };

  window.sendRoleChatMessage = async function (senderRole, channel) {
    const selId = senderRole === "chef" ? "chefChatOrderSelect" : "delChatOrderSelect";
    const inpId = senderRole === "chef" ? "chefChatInput" : "delChatInput";
    const activeChannel = senderRole === "chef"
      ? (document.getElementById("chefChatChannelSelect")?.value || channel || "customer_chef")
      : (document.getElementById("delChatChannelSelect")?.value || channel || "customer_delivery");
    const custSelectId = senderRole === "chef" ? "chefChatCustomerSelect" : "delChatCustomerSelect";
    const orderId = chatOrderFor(document.getElementById(selId)?.value || "GENERAL", activeChannel, document.getElementById(custSelectId)?.value);
    const orderObj = orders.find((x) => x.id === orderId);
    const customerEmail = document.getElementById(custSelectId)?.value || orderObj?.customerEmail || "";
    const inp = document.getElementById(inpId);
    const txt = (inp?.value || "").trim();
    if (!txt) return showToast("Please type a message.");
    if (senderRole === "chef" && activeChannel === "delivery_chef" && (!orderObj || !orderObj.deliveryPartnerEmail)) {
      return showToast("Select an order with an Assigned Delivery Partner to message dispatch.");
    }
    await deliverChatMessage(() => { if (origSendRoleChatMessage) origSendRoleChatMessage(senderRole, activeChannel); }, {
      action: "send_chat_message",
      orderId,
      channel: activeChannel,
      message: txt,
      customerEmail: activeChannel === "delivery_chef" ? "" : customerEmail,
      recipientEmail: activeChannel === "delivery_chef" ? (orderObj?.deliveryPartnerEmail || "") : customerEmail,
      chefEmail: senderRole === "chef" ? (customerProfileData?.email || "") : (orderObj?.chef_email || ""),
      chefName: senderRole === "chef" ? (chefProfileData?.kitchen_name || chefProfileData?.name || "") : (orderObj?.chefName || ""),
      deliveryPartnerEmail: orderObj?.deliveryPartnerEmail || "",
    }, inpId, txt);
  };

  window.sendFloatingChatMessage = async function () {
    const channel = document.getElementById("floatingChatChannelSelect")?.value || (loggedInRole === "chef" ? "customer_chef" : "customer_delivery");
    const orderId = channel === "customer_support"
      ? "SUPPORT"
      : chatOrderFor(document.getElementById("floatingChatOrderSelect")?.value || "GENERAL", channel, document.getElementById("floatingChatCustomerSelect")?.value);
    const inp = document.getElementById("floatingChatInput");
    const txt = (inp?.value || "").trim();
    if (!txt) return showToast("Please type a message.");
    const selectedCustEl = document.getElementById("floatingChatCustomerSelect");
    const selectedChefEl = document.getElementById("floatingChatChefSelect");
    const ordObj = orders.find(x => x.id === orderId);
    const chefEmailVal = (channel === "customer_chef" || channel === "delivery_chef")
      ? (loggedInRole === "chef" ? (customerProfileData?.email || "") : (selectedChefEl?.value || ordObj?.chef_email || ""))
      : "";
    const chefObj = chefEmailVal && Array.isArray(chefsList) ? chefsList.find(c => (c.email || "").toLowerCase() === chefEmailVal.toLowerCase()) : null;
    const chefNameVal = chefObj ? (chefObj.kitchen_name || chefObj.name || "") : (loggedInRole === "chef" ? (chefProfileData?.kitchen_name || "") : (ordObj?.chefName || ""));
    const targetRecipient = loggedInRole === "customer"
      ? (chefEmailVal || ordObj?.deliveryPartnerEmail || customerProfileData?.email || "")
      : (selectedCustEl?.value || document.getElementById("floatingChatRecipientSelect")?.value || ordObj?.customerEmail || "");
    if (channel === "customer_chef" && loggedInRole === "customer" && !selectedChefEl?.value) {
      return showToast("Choose which kitchen you want to message first.");
    }
    if (channel === "customer_delivery" && loggedInRole === "customer" && !ordObj?.deliveryPartnerEmail) {
      return showToast("No delivery partner has accepted your order yet. You can message the Home Chef or Admin Support.");
    }
    if (loggedInRole === "chef" && channel !== "customer_chef" && !(channel === "delivery_chef" && ordObj && ordObj.deliveryPartnerEmail)) {
      return showToast("Select an order with an Assigned Delivery Partner to message dispatch.");
    }
    await deliverChatMessage(() => { if (origSendFloatingChatMessage) origSendFloatingChatMessage(); }, {
      action: "send_chat_message",
      orderId,
      channel,
      message: txt,
      customerEmail: loggedInRole === "customer" ? (customerProfileData?.email || "") : targetRecipient,
      recipientEmail: targetRecipient,
      chefEmail: chefEmailVal,
      chefName: chefNameVal,
      deliveryPartnerEmail: ordObj?.deliveryPartnerEmail || "",
    }, "floatingChatInput", txt);
  };

  window.clearConversationHistory = async function (mode, channel, orderId, customerEmail) {
    if (mode === "display") {
      if (typeof window.setFloatingChatDisplayCleared === "function") {
        window.setFloatingChatDisplayCleared(true);
      }
      renderFloatingChatMessages();
      return showToast("Chat window display cleared (database history preserved).");
    }
    try {
      await apiJson("/api/chat/clear", {
        method: "POST",
        body: JSON.stringify({ channel, orderId, customerEmail }),
      });
      chatMessages = chatMessages.filter((m) => {
        if (channel && m.channel !== channel) return true;
        if (customerEmail && (m.customer_email || "").toLowerCase() !== customerEmail.toLowerCase()) return true;
        return false;
      });
      renderFloatingChatMessages();
      showToast("Selected conversation cleared.");
    } catch (err) {
      showToast(err.message || "Could not clear conversation");
    }
  };

  window.sendAdminSupportReply = async function (recipientEmail, inputId) {
    const inp = document.getElementById(inputId);
    const txt = (inp?.value || "").trim();
    if (!txt) return showToast("Please type a reply.");
    if (inp) inp.value = "";
    await deliverChatMessage(() => {
      if (typeof window.appendLocalSupportReply === "function") window.appendLocalSupportReply(recipientEmail, txt);
    }, {
      action: "send_chat_message",
      orderId: "SUPPORT",
      channel: "customer_support",
      recipientEmail,
      message: txt,
    }, inputId, txt);
  };

  window.verifyDeliveryOtp = async function () {
    const orderId = document.getElementById("delOtpOrderSelect")?.value;
    const otp = (document.getElementById("delOtpInput")?.value || "").trim();
    if (!orderId || !otp) return showToast("Enter order and 4-digit OTP.");
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "verify_delivery_otp", orderId, otp }),
      });
      const o = orders.find((x) => x.id === orderId);
      if (o) o.status = "Order Delivered";
      renderAll();
      refreshDeliveryInsightsLive();
      showToast(`OTP verified! ${orderId} marked Order Delivered.`);
    } catch (err) {
      showToast(err.message || "Invalid OTP");
    }
  };

  window.markNotificationsRead = async function () {
    origMarkNotificationsRead();
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "mark_notifications_read" }),
      });
    } catch (_) {}
  };

  // Opening the bell panel: tell the server the shown notifications are read (no redraw of the list).
  window.syncNotificationsRead = async function () {
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "mark_notifications_read" }),
      });
    } catch (_) {}
  };

  window.adminToggleUser = async function (email) {
    try {
      const res = await apiJson("/api/admin/users/toggle", {
        method: "PATCH",
        body: JSON.stringify({ email }),
      });
      if (adminOverviewData && Array.isArray(adminOverviewData.users)) {
        const u = adminOverviewData.users.find((x) => x.email === email);
        if (u) u.active = res.active;
      }
      renderAdminControlPanels();
      showToast(`${email} ${res.active ? "enabled" : "disabled"}.`);
    } catch (err) {
      showToast(err.message);
    }
  };

  window.adminTogglePromo = async function (promoId) {
    try {
      const res = await apiJson(`/api/admin/promotions/${promoId}`, { method: "PATCH" });
      await bootstrapFromBackend(false);
      showToast(`Promo #${promoId} is now ${res.active ? "Active" : "Inactive"}.`);
    } catch (err) {
      showToast(err.message);
    }
  };

  const wasteForm = document.getElementById("wasteLogForm");
  if (wasteForm) {
    wasteForm.addEventListener(
      "submit",
      async function (e) {
        e.preventDefault();
        e.stopImmediatePropagation();
        const dishName = document.getElementById("wasteDishName").value.trim();
        const preparedQty = parseInt(document.getElementById("wastePreparedQty").value, 10) || 0;
        const soldQty = parseInt(document.getElementById("wasteSoldQty").value, 10) || 0;
        try {
          const res = await apiJson("/api/sync", {
            method: "POST",
            body: JSON.stringify({ action: "log_waste", dishName, preparedQty, soldQty }),
          });
          wasteRecords.unshift(res.record);
          wasteForm.reset();
          renderAll();
          refreshChefInsightsLive();
          showToast(`Logged batch record for "${dishName}"!`);
        } catch (err) {
          showToast(err.message);
        }
      },
      true
    );
  }

  const adminPromoForm = document.getElementById("adminCreatePromoForm");
  if (adminPromoForm) {
    adminPromoForm.addEventListener("submit", async function (e) {
      e.preventDefault();
      const title = document.getElementById("adminPromoTitle").value.trim();
      const code = document.getElementById("adminPromoCode").value.trim().toUpperCase();
      const discount = parseInt(document.getElementById("adminPromoDiscount").value, 10) || 10;
      const start_date = document.getElementById("adminPromoStart")?.value || undefined;
      const end_date = document.getElementById("adminPromoEnd")?.value || undefined;
      try {
        await apiJson("/api/admin/promotions", {
          method: "POST",
          body: JSON.stringify({ title, code, discount, start_date, end_date }),
        });
        adminPromoForm.reset();
        await bootstrapFromBackend(false);
        showToast(`Launched promo ${code} (${discount}% OFF)!`);
      } catch (err) {
        showToast(err.message);
      }
    });
  }

  window.activateSubscription = async function (planId) {
    const previousSub = activeSubscription;
    origActivateSub(planId);
    if (!activeSubscription) return;
    try {
      const res = await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "activate_subscription", plan: activeSubscription }),
      });
      if (res && typeof res.walletBalance === "number") walletBalance = res.walletBalance;
    } catch (err) {
      // The server refused (e.g. not enough wallet balance): undo the optimistic UI change.
      activeSubscription = previousSub;
      const badge = document.getElementById("navSubBadge");
      if (badge && !previousSub) badge.classList.add("d-none");
      const txt = document.getElementById("activeSubStatusText");
      if (txt) txt.textContent = previousSub ? `Active: ${previousSub.name}` : txt.textContent;
      if (typeof renderSubscriptionPlans === "function") renderSubscriptionPlans();
      showToast(err.message);
    }
  };

  // One key per Pay attempt: the server answers a repeated key with the orders it already placed, so a second click
  // or a retry after a lost connection cannot order twice. Changing the cart, coupon or payment starts a new attempt.
  let checkoutAttempt = { of: "", key: "" };
  function checkoutKey(what) {
    const of = JSON.stringify(what);
    if (checkoutAttempt.of !== of) {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      checkoutAttempt = { of, key: Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("") };
    }
    return checkoutAttempt.key;
  }

  let placingOrder = false;
  async function sendOrderOnce(button, body) {
    placingOrder = true;
    if (button) button.disabled = true;
    try {
      const res = await apiJson("/api/sync", { method: "POST", body: JSON.stringify(body) });
      checkoutAttempt = { of: "", key: "" };
      return res;
    } finally {
      placingOrder = false;
      if (button) button.disabled = false;
    }
  }

  window.placeFinalOrder = async function () {
    if (placingOrder) return;
    if (!cart.length) return showToast("Please add food to your cart first!");
    const findD = (id) => (typeof window.findDishById === "function" ? window.findDishById(id) : dishes.find((x) => String(x.id) === String(id)));
    const checkOrderable = (d) => (typeof window.isDishOrderable === "function" ? window.isDishOrderable(d) : Boolean(d && d.published !== false && d.available !== false));
    const effQtyFn = (d) => (typeof window.getEffectiveDishQty === "function" ? window.getEffectiveDishQty(d) : Math.max(0, Number(d?.availableQty ?? 15)));

    for (const c of cart) {
      const d = findD(c.id);
      if (!d) {
        return showToast(`${c.name || "Selected item"} is no longer in the menu.`);
      }
      if (d.published === false) {
        return showToast(`${d.name} is unpublished and cannot be ordered.`);
      }
      if (!checkOrderable(d)) {
        return showToast(`${d.name} is currently unavailable.`);
      }
      const maxAvail = effQtyFn(d);
      if (!d.acceptPreorder && maxAvail > 0 && c.qty > maxAvail) {
        return showToast(`Only ${maxAvail} available for ${d.name}.`);
      }
    }

    const discountEl = document.getElementById("chkDiscount") || document.getElementById("billDiscount");
    const totalEl = document.getElementById("chkTotal") || document.getElementById("billTotal");
    const calcSub = cart.reduce((s, c) => {
      const d = findD(c.id) || c;
      return s + (Number(d.price ?? c.price ?? 0) * (Number(c.qty) || 1));
    }, 0);
    const parsedTotal = parseInt((totalEl ? totalEl.textContent : "0").replace(/[^\d]/g, ""), 10);
    const discount = parseInt((discountEl ? discountEl.textContent : "0").replace(/[^\d]/g, ""), 10) || 0;
    const total = parsedTotal > 0 ? parsedTotal : Math.max(0, calcSub - discount);
    const deliveryAddr = (document.getElementById("chkDeliveryAddress")?.value || "").trim();
    const deliveryPhone = (document.getElementById("chkDeliveryPhone")?.value || "").trim();
    const specialInst = (document.getElementById("chkSpecialInstructions")?.value || "").trim();

    if (selectedPaymentMethod === "Wallet" && walletBalance < total) {
      return showToast("Insufficient Wallet Balance!");
    }

    // The server groups the dishes by kitchen and works out every price itself.
    const items = cart.map((c) => ({ id: c.id, name: (findD(c.id) || c).name, qty: c.qty }));
    const promoCode = appliedPromo && appliedPromo.code ? appliedPromo.code : undefined;
    const orderPayload = {
      checkout_key: checkoutKey([items, promoCode, selectedPaymentMethod]),
      customerAddress: deliveryAddr || undefined,
      customerPhone: deliveryPhone || undefined,
      special_instructions: specialInst,
      promoCode,
      paymentMethod: selectedPaymentMethod,
    };

    try {
      const res = await sendOrderOnce(document.getElementById("placeOrderBtn"), { action: "place_order", order: orderPayload, cart: items });
      if (typeof res.walletBalance === "number") walletBalance = res.walletBalance;
      (res.updatedDishes || []).forEach((ud) => {
        const idx = dishes.findIndex((x) => String(x.id) === String(ud.id));
        if (idx !== -1) dishes[idx] = ud;
      });

      const saved = res.orders;
      const newOnes = saved.filter((o) => !orders.some((x) => x.id === o.id));
      orders.unshift(...newOnes);
      if (Array.isArray(window.conversationsList)) window.conversationsList.unshift(...(res.conversations || []));
      activeTrackingOrderId = saved[0].id;

      document.getElementById("orderSuccessSummary").innerHTML = saved.map((o) => `
        <div class="pb-2 mb-3 border-bottom">
          ${linkedOrderLabel(o) ? `<div class="fw-bold mb-2 gck-wrap" style="color:#1F4D3A;">${linkedOrderLabel(o)}</div>` : ""}
          <div class="d-flex justify-content-between mb-2"><span>Unique Order ID:</span><strong style="color:var(--burgundy);">${o.id}</strong></div>
          <div class="d-flex justify-content-between gap-3 mb-2"><span>Ordered Food Items:</span><strong class="text-end gck-wrap">${o.itemsSummary}</strong></div>
          <div class="d-flex justify-content-between gap-3 mb-2"><span>Home Kitchen:</span><strong class="text-end gck-wrap">${o.chefName || "Home Kitchen"}</strong></div>
          ${saved.length > 1 ? `<div class="d-flex justify-content-between mb-2"><span>Order Total:</span><strong>₹${o.total}</strong></div>` : ""}
        </div>`).join("") + `
        <div class="d-flex justify-content-between mb-2"><span>Payment Mode:</span><strong class="text-success">${saved[0].paymentStatus}</strong></div>
        <div class="d-flex justify-content-between mb-2"><span>Estimated Delivery Time:</span><strong>15–20 mins</strong></div>
        <div class="d-flex justify-content-between fs-6 pt-2 border-top"><span>Total Payment:</span><strong style="color:var(--burgundy);">₹${res.total}</strong></div>
      `;

      cart.splice(0, cart.length);
      appliedPromo = null;
      renderAll();
      navigateCustomerPage("success");
      showToast(saved.length > 1 ? `${saved.length} orders placed successfully!` : `Order ${saved[0].id} Placed Successfully!`);
    } catch (err) {
      showToast(err.message || "Order placement failed");
    }
  };

  window.updateOrderStatus = async function (id, status) {
    // Ask the server first: it refuses invalid changes, and the page must not show a status it did not accept.
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "update_order_status", orderId: id, status }),
      });
      origUpdateOrderStatus(id, status);
    } catch (err) {
      showToast(err.message);
    }
  };

  window.toggleDeliveryOnlineRef = async function () {
    origToggleOnline();
    try {
      await apiJson("/api/sync", {
        method: "POST",
        body: JSON.stringify({ action: "update_delivery_state", online: deliveryOnlineRef }),
      });
    } catch (_) {}
  };

  // "Complete Active" / "Reset Demo" act on the partner's real active order through completeDeliveryOrder
  // (needs the OTP) and updateOrderStatus, which save to the server themselves. The old wrappers here also
  // saved stage 4 and made-up KPI numbers for the demo order #GK1025, even when nothing was delivered.

  // Home Chef Subscription & Admin Management APIs
  window.refreshChefSubscriptions = async function () {
    try {
      const data = await apiJson("/api/chef/subscriptions", { method: "GET" });
      if (typeof chefSubPlans !== "undefined") chefSubPlans = data.plans || [];
      if (typeof chefSubHistory !== "undefined") chefSubHistory = data.history || [];
      if (typeof chefCurrentSub !== "undefined") chefCurrentSub = data.current_subscription || null;
      if (typeof chefGatewayConfigured !== "undefined") chefGatewayConfigured = Boolean(data.razorpay_configured);
      if (typeof renderChefSubscriptions === "function") renderChefSubscriptions();
    } catch (_) {}
  };

  window.startChefSubCheckout = async function (packageId) {
    try {
      const res = await apiJson("/api/chef/subscriptions/checkout", {
        method: "POST",
        body: JSON.stringify({ package_id: packageId }),
      });
      if (typeof chefSubSelectedCheckout !== "undefined") {
        chefSubSelectedCheckout = res;
      }
      if (res.gateway_configured && res.gateway_order_id && typeof window.Razorpay === "function") {
        const rzp = new window.Razorpay({
          key: res.razorpay_key_id,
          amount: Number(res.subscription.amount) * 100,
          currency: "INR",
          name: "Gated Community Kitchen",
          description: res.subscription.package_name,
          order_id: res.gateway_order_id,
          handler: async function (resp) {
            try {
              await apiJson("/api/chef/subscriptions/confirm-payment", {
                method: "POST",
                body: JSON.stringify({
                  subscription_id: res.subscription.subscription_id,
                  razorpay_order_id: resp.razorpay_order_id,
                  razorpay_payment_id: resp.razorpay_payment_id,
                  razorpay_signature: resp.razorpay_signature,
                }),
              });
              await window.refreshChefSubscriptions();
              showToast(`${res.subscription.package_name} activated!`);
            } catch (err) {
              showToast(err.message);
            }
          },
        });
        rzp.open();
        return;
      }
      await window.refreshChefSubscriptions();
      showToast(res.message || "Subscription created in Pending Payment status.");
    } catch (err) {
      showToast(err.message || "Unable to initiate subscription checkout.");
    }
  };

  window.submitChefSubPaymentRef = async function (subId) {
    const inp = document.getElementById(`chefSubTxRef-${subId}`);
    const txRef = (inp ? inp.value : "").trim();
    if (!txRef || txRef.length < 6) {
      return showToast("Please enter a valid payment UTR / transaction reference (min 6 characters).");
    }
    try {
      const res = await apiJson("/api/chef/subscriptions/confirm-payment", {
        method: "POST",
        body: JSON.stringify({
          subscription_id: subId,
          transaction_reference: txRef,
        }),
      });
      await window.refreshChefSubscriptions();
      showToast(res.message || "Payment reference submitted for verification.");
    } catch (err) {
      showToast(err.message || "Payment confirmation failed.");
    }
  };

  window.saveAdminChefSubPrices = async function (e) {
    if (e) e.preventDefault();
    const wk = document.getElementById("adminWeeklyPlanPrice")?.value;
    const mo = document.getElementById("adminMonthlyPlanPrice")?.value;
    try {
      const res = await apiJson("/api/admin/subscriptions/plans", {
        method: "POST",
        body: JSON.stringify({
          weekly_price: wk !== "" ? Number(wk) : null,
          monthly_price: mo !== "" ? Number(mo) : null,
        }),
      });
      if (typeof chefSubPlans !== "undefined") chefSubPlans = res.plans || [];
      await bootstrapFromBackend(false);
      showToast("Home Chef subscription package prices updated in MongoDB!");
    } catch (err) {
      showToast(err.message || "Failed to update subscription prices.");
    }
  };

  window.adminVerifyChefSubPayment = async function (subId, decision) {
    const refInput = document.getElementById(`adminSubTxInput-${subId}`);
    const txRef = refInput ? refInput.value.trim() : "";
    try {
      await apiJson(`/api/admin/subscriptions/${encodeURIComponent(subId)}/verify-payment`, {
        method: "POST",
        body: JSON.stringify({ decision: decision || "approve", transaction_reference: txRef }),
      });
      await bootstrapFromBackend(false);
      showToast(decision === "reject" ? `Subscription ${subId} rejected.` : `Subscription ${subId} payment verified & activated!`);
    } catch (err) {
      showToast(err.message || "Failed to verify subscription payment.");
    }
  };

  window.adminSetChefApproval = async function (email, approvalStatus) {
    try {
      await apiJson(`/api/admin/chefs/${encodeURIComponent(email)}/approval`, {
        method: "PATCH",
        body: JSON.stringify({ approval_status: approvalStatus }),
      });
      await bootstrapFromBackend(false);
      showToast(`Chef ${email} marked ${approvalStatus}.`);
    } catch (err) {
      showToast(err.message || "Failed to update chef approval.");
    }
  };

  window.refreshAdminDashboardLive = async function () {
    try {
      const [insights, subsData] = await Promise.all([
        apiJson("/api/admin/insights", { method: "GET" }),
        apiJson("/api/admin/subscriptions", { method: "GET" }),
      ]);
      adminInsightsData = insights;
      if (adminOverviewData) {
        adminOverviewData.chefSubscriptions = subsData.subscriptions || [];
        adminOverviewData.chefSubscriptionPlans = subsData.plans || [];
      }
      if (typeof chefSubPlans !== "undefined") chefSubPlans = subsData.plans || [];
      renderAdminControlPanels();
      renderCharts();
    } catch (_) {}
  };

  // Optional AI search enhancement on Enter key (Food Menu + Smart Search)
  ["smartSearchInput", "menuSearchInput"].forEach((sid) => {
    const el = document.getElementById(sid);
    if (!el) return;
    el.addEventListener("keydown", async function (e) {
      if (e.key !== "Enter") return;
      e.preventDefault();
      const q = el.value.trim();
      if (!q) return renderCustomerMenu();
      try {
        const parsed = await apiJson("/api/search/parse", {
          method: "POST",
          body: JSON.stringify({ query: q }),
        });
        if (parsed.category) {
          if (["Healthy", "Healthy Breakfast", "Healthy Lunch", "Healthy Drinks", "Protein Snacks", "Protein-Rich Foods"].includes(parsed.category)) {
            if (typeof healthySubFilter !== "undefined" && parsed.category !== "Healthy") healthySubFilter = parsed.category;
          } else {
            categoryFilter = parsed.category;
          }
        }
        renderCustomerMenu();
        const details = [parsed.diet, parsed.category, parsed.max_price ? `<= ₹${parsed.max_price}` : null]
          .filter(Boolean)
          .join(" • ");
        if (details) showToast(`Smart Search (${parsed.source}): ${details}`);
      } catch (_) {
        renderCustomerMenu();
      }
    });
  });

  window.addEventListener("DOMContentLoaded", () => {
    bootstrapFromBackend(true);
  });
})();
