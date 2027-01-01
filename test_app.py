"""Automated unit & integration tests for Gated Community Kitchen."""

import io
import logging
import math
import os
import random
import re
import sys
import threading
import unittest
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

os.environ["GCK_FORCE_LOCAL_DB"] = "1"
os.environ["ADMIN_DEFAULT_PASSWORD"] = ""  # not the one from .env: the tests sign in with the built-in default
for _name in ("DEMO_PASSWORD", "RENDER", "PROXY_COUNT", "LOG_PROXY_INFO"):
    os.environ[_name] = ""  # not the ones from .env

from pymongo.errors import ServerSelectionTimeoutError

from app import INDIA_TZ, RequestReads, _compute_chef_sales, _doc_date_str, create_app
from db import COLLECTIONS, DatabaseManager, _mask_mongo_uri, reset_db_manager_for_tests


class GatedCommunityKitchenTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.dbm = reset_db_manager_for_tests()
        self.app = create_app(db_manager=self.dbm)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def _login(self, role: str, email: str, flat_no: str, password: str):
        return self.client.post(
            "/api/auth/login",
            json={"role": role, "email": email, "flat_no": flat_no, "password": password},
        )

    def test_01_index_and_backend_sync_served(self) -> None:
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        body = resp.get_data(as_text=True)
        resp.close()
        self.assertIn("Gated Community Kitchen", body)
        self.assertIn("mainRegisterForm", body)
        self.assertIn("authModeBtn-signup", body)
        self.assertIn('<script src="/backend_sync.js"></script>', body)

        js_resp = self.client.get("/backend_sync.js")
        self.assertEqual(js_resp.status_code, 200)
        js_body = js_resp.get_data(as_text=True)
        js_resp.close()
        self.assertIn("/api/bootstrap", js_body)
        self.assertIn("/api/auth/register", js_body)

    def test_02_health_reports_all_15_collections(self) -> None:
        resp = self.client.get("/api/health")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["collections_expected"], len(COLLECTIONS))
        self.assertIn("conversations", data["collections"])
        self.assertIn("chat_messages", data["collections"])
        self.assertEqual(set(data["collections"]), set(COLLECTIONS))
        self.assertIn("database_connected", data)
        self.assertIn("database_name", data)
        self.assertIn("database_url", data)
        self.assertEqual(
            _mask_mongo_uri("mongodb+srv://adminUser:superSecret123@cluster0.abc.mongodb.net/gck"),
            "mongodb+srv://adminUser:****@cluster0.abc.mongodb.net/gck",
        )

    def test_03_authentication_and_flat_verification(self) -> None:
        bad_flat = self._login("customer", "ananya@emeraldheights.in", "Z-999", "customer123")
        self.assertEqual(bad_flat.status_code, 401)

        bad_pass = self._login("customer", "ananya@emeraldheights.in", "B-402", "wrongpass")
        self.assertEqual(bad_pass.status_code, 401)

        ok = self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["user"]["role"], "customer")

    def test_04_strict_role_isolation(self) -> None:
        # Unauthenticated sync must fail
        unauth = self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"name": "Test", "price": 50}})
        self.assertEqual(unauth.status_code, 401)

        # Customer cannot publish dishes or view admin analytics
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        forbidden_dish = self.client.post(
            "/api/sync",
            json={"action": "publish_dish", "dish": {"name": "Unauthorized Dish", "price": 100}},
        )
        self.assertEqual(forbidden_dish.status_code, 403)

        forbidden_analytics = self.client.get("/api/analytics")
        self.assertEqual(forbidden_analytics.status_code, 403)

    def test_05_customer_order_deducts_inventory_and_wallet(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        initial_dish = self.dbm.collection("food_items").find_one({"id": 101})
        initial_qty = initial_dish["availableQty"]

        resp = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 101, "qty": 2}],
                "order": {
                    "id": "#GK9901",
                    "chefName": "Priya's Home Kitchen",
                    "pickupFlat": "Flat A-204",
                    "itemsSummary": "2x Homemade Idli Sambar & Chutney",
                    "total": 130,
                    "discount": 0,
                    "paymentMethod": "Wallet",
                    "paymentStatus": "Paid via Wallet",
                    "status": "In Apartment (Delivery)",
                },
            },
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertEqual(data["walletBalance"], 1870)

        updated_dish = self.dbm.collection("food_items").find_one({"id": 101})
        self.assertEqual(updated_dish["availableQty"], initial_qty - 2)
        self.assertIsNotNone(self.dbm.collection("orders").find_one({"id": "#GK9901"}))
        self.assertIsNotNone(self.dbm.collection("payments").find_one({"order_id": "#GK9901"}))

    def test_06_customer_subscription_activation(self) -> None:
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        resp = self.client.post(
            "/api/sync",
            json={
                "action": "activate_subscription",
                "plan": {"id": "sub-weekly", "name": "Weekly Homestyle Lunch Plan", "price": 899},
            },
        )
        self.assertEqual(resp.status_code, 200)
        cust = self.dbm.collection("customers").find_one({"email": "ananya@emeraldheights.in"})
        self.assertEqual(cust["active_subscription"]["id"], "sub-weekly")

    def test_07_chef_publishes_dish_and_updates_order(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        pub = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": 999,
                    "name": "Homemade Pongal & Vada",
                    "category": "Breakfast",
                    "diet": "Veg",
                    "price": 75,
                    "availableQty": 12,
                },
            },
        )
        self.assertEqual(pub.status_code, 201)
        self.assertIsNotNone(self.dbm.collection("food_items").find_one({"id": 999}))
        self.assertIsNotNone(self.dbm.collection("food_inventory").find_one({"dish_id": 999}))

        bad_status = self.client.patch(
            "/api/orders/%23ORD-1003/status",
            json={"status": "Picked from Chef"},
        )
        self.assertEqual(bad_status.status_code, 400)

        # #ORD-1003 belongs to Zoya's Spice Box, so Priya may not change it
        other_chef = self.client.patch(
            "/api/orders/%23ORD-1003/status",
            json={"status": "Food Preparation Started"},
        )
        self.assertEqual(other_chef.status_code, 403)

        self.client.post("/api/auth/logout")
        self._login("chef", "zoya.chef@emeraldheights.in", "B-305", "chef123")
        # #ORD-1003 is already "Food Ready for Delivery": the kitchen may not move it back a step.
        status_resp = self.client.patch(
            "/api/orders/%23ORD-1003/status",
            json={"status": "Food Preparation Started"},
        )
        self.assertEqual(status_resp.status_code, 400)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": "#ORD-1003"})["status"], "Food Ready for Delivery")

    def test_08_delivery_partner_stage_and_online_sync(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")
        resp = self.client.post(
            "/api/sync",
            json={
                "action": "update_delivery_state",
                "online": False,
                "stage": 4,
                "orderId": "#GK1025",
                "kpi": {"new_orders": 6, "picked_up": 3, "in_delivery": 3, "completed": 13},
            },
        )
        self.assertEqual(resp.status_code, 200)
        partner = self.dbm.collection("delivery_partners").find_one({"email": "arun.delivery@emeraldheights.in"})
        self.assertFalse(partner["online"])
        self.assertEqual(partner["delivery_stage"], 4)
        # Dashboard state never marks an order delivered; only the resident's OTP does.
        self.assertNotIn(self.dbm.collection("orders").find_one({"id": "#GK1025"})["status"], ("Delivered", "Order Delivered"))

    def test_09_admin_analytics_and_smart_search_parser(self) -> None:
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        analytics = self.client.get("/api/analytics")
        self.assertEqual(analytics.status_code, 200)
        self.assertIn("total_gross_revenue", analytics.get_json()["analytics"])

        search = self.client.post("/api/search/parse", json={"query": "vegetarian breakfast under ₹100"})
        self.assertEqual(search.status_code, 200)
        parsed = search.get_json()
        self.assertEqual(parsed["diet"], "Veg")
        self.assertEqual(parsed["category"], "Breakfast")
        self.assertEqual(parsed["max_price"], 100)

    def test_10_user_registration_for_roles_and_validation(self) -> None:
        # Administrator accounts can never be created through public sign-up
        admin_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "admin",
                "name": "Community Co-Admin",
                "email": "coadmin@emeraldheights.in",
                "block": "Clubhouse",
                "flat_no": "Admin-02",
                "password": "password123",
                "confirm_password": "password123",
            },
        )
        self.assertEqual(admin_reg.status_code, 403)
        self.assertIsNone(self.dbm.collection("users").find_one({"email": "coadmin@emeraldheights.in"}))
        self.client.post("/api/auth/logout")

        # Reject mismatched password
        mismatch = self.client.post(
            "/api/auth/register",
            json={
                "role": "customer",
                "name": "Kavya Menon",
                "email": "kavya@emeraldheights.in",
                "block": "Block C",
                "flat_no": "C-304",
                "password": "password123",
                "confirm_password": "different123",
            },
        )
        self.assertEqual(mismatch.status_code, 400)

        # Successful customer registration
        cust_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "customer",
                "name": "Kavya Menon",
                "email": "kavya@emeraldheights.in",
                "block": "Block C",
                "flat_no": "C-304",
                "password": "password123",
                "confirm_password": "password123",
            },
        )
        self.assertEqual(cust_reg.status_code, 201)
        self.assertEqual(cust_reg.get_json()["walletBalance"], 2000)
        self.assertIsNotNone(self.dbm.collection("users").find_one({"email": "kavya@emeraldheights.in"}))
        self.assertIsNotNone(self.dbm.collection("customers").find_one({"email": "kavya@emeraldheights.in"}))

        # Duplicate email rejected
        dup_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "customer",
                "name": "Kavya Duplicate",
                "email": "kavya@emeraldheights.in",
                "block": "Block C",
                "flat_no": "C-304",
                "password": "password123",
                "confirm_password": "password123",
            },
        )
        self.assertEqual(dup_reg.status_code, 409)

        # Logout and log back in with newly registered customer
        self.client.post("/api/auth/logout")
        relogin = self._login("customer", "kavya@emeraldheights.in", "C-304", "password123")
        self.assertEqual(relogin.status_code, 200)
        self.assertEqual(relogin.get_json()["user"]["name"], "Kavya Menon")

    def test_11_chef_and_delivery_registration(self) -> None:
        chef_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "chef",
                "name": "Lakshmi Iyer",
                "email": "lakshmi.chef@emeraldheights.in",
                "block": "Block D",
                "flat_no": "D-202",
                "kitchen_name": "Lakshmi's Filter Kitchen",
                "password": "chefpass123",
                "confirm_password": "chefpass123",
            },
        )
        self.assertEqual(chef_reg.status_code, 201)
        chef_doc = self.dbm.collection("chefs").find_one({"email": "lakshmi.chef@emeraldheights.in"})
        self.assertIsNotNone(chef_doc)
        self.assertEqual(chef_doc["kitchen_name"], "Lakshmi's Filter Kitchen")

        # Newly registered chef can immediately publish a dish
        dish_resp = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {"id": 888, "name": "Curd Rice & Pickle", "price": 70, "availableQty": 10},
            },
        )
        self.assertEqual(dish_resp.status_code, 201)
        self.assertEqual(dish_resp.get_json()["dish"]["chef"], "Lakshmi's Filter Kitchen")

        # Delivery partner registration
        del_reg = self.client.post(
            "/api/auth/register",
            json={
                "role": "delivery",
                "name": "Vikram",
                "email": "vikram.del@emeraldheights.in",
                "block": "Block B",
                "flat_no": "Gate-2",
                "password": "delpass123",
                "confirm_password": "delpass123",
            },
        )
        self.assertEqual(del_reg.status_code, 201)
        self.assertIsNotNone(self.dbm.collection("delivery_partners").find_one({"email": "vikram.del@emeraldheights.in"}))

    def test_12_chef_inventory_waste_and_customer_review_notifications(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        stock = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 101, "availableQty": 25},
        )
        self.assertEqual(stock.status_code, 200)
        self.assertEqual(self.dbm.collection("food_items").find_one({"id": 101})["availableQty"], 25)

        waste = self.client.post(
            "/api/sync",
            json={"action": "log_waste", "dishName": "Idli Batch", "preparedQty": 25, "soldQty": 24},
        )
        self.assertEqual(waste.status_code, 201)
        self.assertEqual(waste.get_json()["record"]["leftover_qty"], 1)

        delete_res = self.client.post("/api/sync", json={"action": "delete_dish", "dishId": 102})
        self.assertEqual(delete_res.status_code, 200)
        self.assertIsNone(self.dbm.collection("food_items").find_one({"id": 102}))

        self.client.post("/api/auth/logout")
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        rev = self.client.post(
            "/api/sync",
            json={"action": "submit_review", "orderId": "#GK1025", "rating": 5, "comment": "Fresh and tasty!"},
        )
        self.assertEqual(rev.status_code, 201)
        self.assertTrue(self.dbm.collection("orders").find_one({"id": "#GK1025"})["reviewed"])

        read_notifs = self.client.post("/api/sync", json={"action": "mark_notifications_read"})
        self.assertEqual(read_notifs.status_code, 200)

    def test_13_delivery_otp_and_unrestricted_admin_controls(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")
        bad_otp = self.client.post(
            "/api/sync",
            json={"action": "verify_delivery_otp", "orderId": "#GK1025", "otp": "0000"},
        )
        self.assertEqual(bad_otp.status_code, 400)

        good_otp = self.client.post(
            "/api/sync",
            json={"action": "verify_delivery_otp", "orderId": "#GK1025", "otp": "4821"},
        )
        self.assertEqual(good_otp.status_code, 200)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": "#GK1025"})["status"], "Order Delivered")

        self.client.post("/api/auth/logout")
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")

        # Admin can run every module: overview, create/toggle promo, toggle user, place order, publish dish
        overview = self.client.get("/api/admin/overview")
        self.assertEqual(overview.status_code, 200)
        self.assertGreaterEqual(len(overview.get_json()["users"]), 4)

        promo = self.client.post(
            "/api/admin/promotions",
            json={"title": "Sunday Special", "code": "SUNDAY25", "discount": 25},
        )
        self.assertEqual(promo.status_code, 201)
        promo_id = promo.get_json()["promotion"]["id"]

        toggle_p = self.client.patch(f"/api/admin/promotions/{promo_id}")
        self.assertEqual(toggle_p.status_code, 200)
        self.assertFalse(toggle_p.get_json()["active"])

        toggle_u = self.client.patch("/api/admin/users/toggle", json={"email": "rohan@emeraldheights.in"})
        self.assertEqual(toggle_u.status_code, 200)
        self.assertFalse(toggle_u.get_json()["active"])

        admin_order = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 101, "qty": 1}],
                "order": {"id": "#GK9950", "total": 65, "paymentMethod": "Wallet", "paymentStatus": "Paid via Wallet"},
            },
        )
        # Admins manage the platform but never order (cart/checkout/order refuse an admin session).
        self.assertEqual(admin_order.status_code, 403)
        self.assertIsNone(self.dbm.collection("orders").find_one({"id": "#GK9950"}))

    def test_14_chef_availability_hybrid_waste_prevention_and_insights(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")

        # Chef availability management (available / busy / unavailable)
        avail = self.client.post("/api/sync", json={"action": "update_chef_availability", "status": "busy"})
        self.assertEqual(avail.status_code, 200)
        self.assertEqual(
            self.dbm.collection("chefs").find_one({"email": "priya.chef@emeraldheights.in"})["availability_status"],
            "busy",
        )

        # Hybrid food preparation + zero quantity auto-unavailable
        hybrid_zero = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 101, "availableQty": 0, "acceptPreorder": True},
        )
        self.assertEqual(hybrid_zero.status_code, 200)
        self.assertTrue(hybrid_zero.get_json()["available"])

        no_preorder_zero = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 101, "availableQty": 0, "acceptPreorder": False},
        )
        self.assertEqual(no_preorder_zero.status_code, 200)
        self.assertFalse(no_preorder_zero.get_json()["available"])
        self.assertFalse(self.dbm.collection("food_items").find_one({"id": 101})["available"])

        # Chef daily earnings & demand prediction
        insights = self.client.get("/api/chef/insights")
        self.assertEqual(insights.status_code, 200)
        ins_data = insights.get_json()
        self.assertEqual(ins_data["availability_status"], "busy")
        self.assertEqual(ins_data["daily_earnings"]["commission_rate_pct"], 10)
        self.assertGreater(len(ins_data["demand_prediction"]), 0)

    def test_15_bulk_order_commission_admin_insights_and_csv_report(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        bulk = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [],
                "order": {
                    "id": "#BLK2001",
                    "order_type": "bulk",
                    "event_date": "2026-12-20",
                    "chefName": "Priya's Home Kitchen",
                    "itemsSummary": "20x Homemade Idli Sambar & Chutney",
                    "items": [{"id": 101, "name": "Homemade Idli Sambar & Chutney", "qty": 20, "price": 65}],
                    "total": 1170,
                    "paymentMethod": "UPI",
                    "paymentStatus": "Paid via UPI QR",
                },
            },
        )
        self.assertEqual(bulk.status_code, 201)
        order_doc = bulk.get_json()["order"]
        self.assertEqual(order_doc["order_type"], "bulk")
        self.assertEqual(order_doc["platform_commission"], 117)
        self.assertEqual(order_doc["chef_net_earning"], 1053)

        self.client.post("/api/auth/logout")
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")

        insights = self.client.get("/api/admin/insights")
        self.assertEqual(insights.status_code, 200)
        ins = insights.get_json()
        self.assertGreater(ins["revenue_streams"]["commission_revenue"], 0)
        self.assertGreater(ins["revenue_streams"]["bulk_order_revenue"], 0)
        self.assertGreaterEqual(len(ins["best_chefs"]), 1)
        self.assertGreaterEqual(len(ins["inactive_chefs"]), 1)
        self.assertGreaterEqual(len(ins["most_ordered_items"]), 1)
        self.assertIn("wastage_report", ins)
        self.assertIn("satisfaction_report", ins)

        csv_resp = self.client.get("/api/admin/sales-report")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("text/csv", csv_resp.content_type)
        csv_text = csv_resp.get_data(as_text=True)
        csv_resp.close()
        self.assertIn("Platform Commission 10%", csv_text)
        self.assertIn("#BLK2001", csv_text)

    def test_16_dynamic_festivals_11_pages_profile_and_cancel(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        # Verify all 11 dedicated customer pages, uploaded template Petrol Teal/White theme, 4-role login & fixed chatbox
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for pid in (
            "page-cust-home", "page-cust-menu", "page-cust-details",
            "page-cust-cart", "page-cust-offers", "page-cust-checkout", "page-cust-success",
            "page-cust-tracking", "page-cust-orders", "page-cust-profile",
        ):
            self.assertIn(pid, html)
        self.assertIn("#FBFAF6", html)
        self.assertIn("#FFFFFF", html)
        self.assertIn("#1B1F1A", html)
        self.assertIn("#1F4D3A", html)
        self.assertIn("#D9622B", html)
        self.assertIn("#F4B860", html)
        self.assertIn("#E7F0EA", html)
        self.assertNotIn("#0B1F3A", html)
        self.assertNotIn("#176B52", html)
        self.assertNotIn("#C96B45", html)
        self.assertNotIn("#6D1F36", html)
        for pid in ("navCustProfileBtn", "profAvatarImg", "profDietPrefInput", "profSpicePrefInput", "profDeliveryNotesInput", "profTotalSpent", "publicLandingMount", "authModalOverlay", "custHomeEditorialMount"):
            self.assertIn(f'id="{pid}"', html)
        self.assertIn("Bricolage Grotesque", html)
        self.assertIn("Inter", html)
        self.assertIn('id="loginEmail"', html)
        self.assertIn('id="loginPassword"', html)
        self.assertNotIn('id="loginFlatNo"', html)
        for rid in ("roleTab-customer", "roleTab-chef", "roleTab-delivery", "roleTab-admin"):
            self.assertIn(f'id="{rid}"', html)
        for fid in ("gckFloatingChatRoot", "gckFloatingChatBox", "gckChatFabBtn", "adminSidebarNav"):
            self.assertIn(f'id="{fid}"', html)

        # Dynamic festival promotions: expired rejected, active accepted
        active_promos = self.client.get("/api/promotions/active").get_json()["promotions"]
        active_codes = {p["code"] for p in active_promos}
        self.assertIn("WEEKEND10", active_codes)
        self.assertNotIn("EXPIRED30", active_codes)

        bad_coupon = self.client.post("/api/promotions/validate", json={"code": "EXPIRED30"})
        self.assertEqual(bad_coupon.status_code, 404)
        good_coupon = self.client.post("/api/promotions/validate", json={"code": "WEEKEND10"})
        self.assertEqual(good_coupon.status_code, 200)

        # Customer profile update + order placement + cancellation
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        os.environ["GCK_DEMO_PAYMENTS"] = "1"
        self.addCleanup(os.environ.pop, "GCK_DEMO_PAYMENTS", None)
        prof = self.client.patch(
            "/api/customer/profile",
            json={
                "name": "Ananya R. Sharma",
                "phone": "+91 99999 88888",
                "block": "Block B",
                "flat_no": "B-402",
                "saved_address": "Tower B, Flat B-402, Near Clubhouse",
                "diet_preference": "Pure Veg",
                "spice_preference": "Mild",
                "delivery_notes": "Ring bell once",
                "wallet_topup": 500,
            },
        )
        self.assertEqual(prof.status_code, 200)
        prof_json = prof.get_json()
        self.assertEqual(prof_json["profile"]["phone"], "+91 99999 88888")
        self.assertEqual(prof_json["profile"]["diet_preference"], "Pure Veg")
        self.assertEqual(prof_json["profile"]["spice_preference"], "Mild")
        self.assertEqual(prof_json["profile"]["delivery_notes"], "Ring bell once")
        self.assertGreaterEqual(prof_json["walletBalance"], 2500)

        placed = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 101, "qty": 1}],
                "order": {"id": "#GK7700", "total": 65, "paymentMethod": "COD", "paymentStatus": "Cash on Delivery"},
            },
        )
        self.assertEqual(placed.status_code, 201)
        self.assertEqual(placed.get_json()["order"]["status"], "Order Placed")

        cancel_res = self.client.post("/api/orders/%23GK7700/cancel")
        self.assertEqual(cancel_res.status_code, 200)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": "#GK7700"})["status"], "Cancelled")

    def test_17_username_login_chef_profile_approve_reject_and_review_reply(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        # Login by username without flat_no (plus login by full name)
        by_user = self.client.post(
            "/api/auth/login",
            json={"role": "chef", "username": "priya", "password": "chef123"},
        )
        self.assertEqual(by_user.status_code, 200)
        self.assertEqual(by_user.get_json()["user"]["username"], "priya")

        # Update chef individual profile picture, specialty & bio
        prof = self.client.post(
            "/api/chef/profile",
            json={
                "name": "Priya R. Iyer",
                "kitchen_name": "Priya's Home Kitchen",
                "specialty": "Authentic Tamil & Homestyle Thalis",
                "bio": "Freshly cooked zero-preservative meals.",
                "profile_pic": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
            },
        )
        self.assertEqual(prof.status_code, 200)
        self.assertTrue(prof.get_json()["chef"]["profile_pic"].startswith("data:image/png;base64,"))

        # Update dish price, maxDailyQty, and explicit available flag
        upd = self.client.post(
            "/api/sync",
            json={
                "action": "update_dish_stock",
                "dishId": 101,
                "price": 75,
                "availableQty": 10,
                "maxDailyQty": 30,
                "available": True,
            },
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.get_json()["price"], 75)
        self.assertEqual(upd.get_json()["maxDailyQty"], 30)

        toggled_off = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 101, "available": False},
        )
        self.assertEqual(toggled_off.status_code, 200)
        self.assertFalse(toggled_off.get_json()["available"])

        # Customer places 2 orders -> Chef approves one and rejects the other
        self.client.post("/api/auth/logout")
        by_name = self.client.post(
            "/api/auth/login",
            json={"role": "customer", "username": "Ananya Sharma", "password": "customer123"},
        )
        self.assertEqual(by_name.status_code, 200)
        for oid in ("#GK8801", "#GK8802"):
            r = self.client.post(
                "/api/sync",
                json={
                    "action": "place_order",
                    "cart": [{"id": 102, "qty": 1}],
                    "order": {"id": oid, "chefName": "Priya's Home Kitchen", "total": 85, "paymentMethod": "COD"},
                },
            )
            self.assertEqual(r.status_code, 201)

        self.client.post("/api/auth/logout")
        self.client.post("/api/auth/login", json={"role": "chef", "username": "priya", "password": "chef123"})

        approve = self.client.post(
            "/api/sync",
            json={"action": "chef_order_decision", "orderId": "#GK8801", "decision": "approve"},
        )
        self.assertEqual(approve.status_code, 200)
        self.assertEqual(approve.get_json()["status"], "Order Accepted by Home Chef")

        reject = self.client.post(
            "/api/sync",
            json={"action": "chef_order_decision", "orderId": "#GK8802", "decision": "reject", "reason": "Sold out for today"},
        )
        self.assertEqual(reject.status_code, 200)
        self.assertEqual(reject.get_json()["status"], "Rejected by Home Chef")

        # Chef replies to a customer review
        reply = self.client.post(
            "/api/sync",
            json={"action": "reply_review", "orderId": "#GK1025", "reply": "Thank you Ananya! Glad you enjoyed the idlis."},
        )
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(
            self.dbm.collection("reviews").find_one({"order_id": "#GK1025"})["chef_reply"],
            "Thank you Ananya! Glad you enjoyed the idlis.",
        )

    def test_18_waste_analytics_period_earnings_and_calendar_reports(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        insights = self.client.get("/api/chef/insights")
        self.assertEqual(insights.status_code, 200)
        ins = insights.get_json()
        self.assertIn("weekly_earnings", ins)
        self.assertIn("monthly_earnings", ins)
        self.assertIn("top_revenue_items", ins)
        self.assertIn("waste_summary", ins)
        self.assertGreater(ins["waste_summary"]["total_prepared"], 0)
        self.assertIn("recommended_max_daily_qty", ins["demand_prediction"][0])

        cal_res = self.client.get("/api/reports/calendar?scope=chef")
        self.assertEqual(cal_res.status_code, 200)
        cal_data = cal_res.get_json()
        self.assertGreaterEqual(len(cal_data["days"]), 28)
        self.assertIn("period_summaries", cal_data)
        self.assertGreater(cal_data["period_summaries"]["monthly"]["orders_count"], 0)

        # Verify UI contains the focused Chef order-management dashboard, profile tab & no chef calendar
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for elem_id in ("chefWasteChart", "chefWasteRatioChart", "chefDemandChart", "topDishesSalesChart", "adminCalendarGrid", "chefOrdersFilterBar", "chef-profile-pane"):
            self.assertIn(elem_id, html)
        self.assertNotIn("chefCalendarGrid", html)
        self.assertNotIn("chef-calendar-pane", html)

    def test_19_delivery_workflow_charges_eta_chat_reviews_and_calendar(self) -> None:
        self.dbm.seed_legacy_demo_data_for_tests()
        # 1. Customer places an order & chats with Chef
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        placed = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 101, "qty": 2}],
                "order": {
                    "id": "#GK9980",
                    "chefName": "Priya's Home Kitchen",
                    "total": 130,
                    "paymentMethod": "UPI",
                },
            },
        )
        self.assertEqual(placed.status_code, 201)

        c_chef = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#GK9980", "channel": "customer_chef", "message": "How long for prep?"},
        )
        self.assertEqual(c_chef.status_code, 201)

        # 2. Home Chef approves order, prepares it & replies in chat
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        self.assertEqual(
            self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": "#GK9980", "decision": "approve"}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": "#GK9980", "channel": "customer_chef", "message": "Cooking fresh now, 10 mins!"}).status_code,
            201,
        )
        for step in ("Food Preparation Started", "Packing"):
            self.assertEqual(self.client.post("/api/sync", json={"action": "update_order_status", "orderId": "#GK9980", "status": step}).status_code, 200)

        # 3. Delivery Partner accepts, updates charges & commission, marks Picked Up with ETA, chats & marks Delivered
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")

        acc = self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": "#GK9980"})
        self.assertEqual(acc.status_code, 200)
        self.assertEqual(acc.get_json()["order"]["status"], "Packing")  # accepting keeps the kitchen status
        self.assertEqual(acc.get_json()["order"]["deliveryPartner"], "Arun Kumar")

        chg = self.client.post(
            "/api/sync",
            json={"action": "delivery_update_charges", "orderId": "#GK9980", "deliveryCharge": 40, "commissionPct": 75},
        )
        self.assertEqual(chg.status_code, 200)
        self.assertEqual(chg.get_json()["delivery_charge"], 40)
        self.assertEqual(chg.get_json()["delivery_commission"], 30)

        # Priya marks it ready and reads the pickup OTP to Arun, who enters it to collect the food.
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        self.client.post("/api/sync", json={"action": "update_order_status", "orderId": "#GK9980", "status": "Food Ready for Delivery"})
        pickup_code = next(o for o in self.client.get("/api/orders").get_json()["orders"] if o["id"] == "#GK9980")["pickup_otp"]
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")
        pickup = self.client.post(
            "/api/sync",
            json={"action": "delivery_pickup_order", "orderId": "#GK9980", "etaTime": "7:30 PM", "pickupOtp": pickup_code},
        )
        self.assertEqual(pickup.status_code, 200)
        self.assertEqual(pickup.get_json()["order"]["status"], "Handed to Delivery Partner")
        self.assertIn("7:30 PM", pickup.get_json()["estimated_arrival_msg"])

        c_del = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#GK9980", "channel": "customer_delivery", "message": "Picked up! Arriving by 7:30 PM."},
        )
        self.assertEqual(c_del.status_code, 201)

        no_otp = self.client.post("/api/sync", json={"action": "delivery_mark_delivered", "orderId": "#GK9980"})
        self.assertEqual(no_otp.status_code, 400)
        delivered = self.client.post(
            "/api/sync",
            json={"action": "delivery_mark_delivered", "orderId": "#GK9980", "otp": placed.get_json()["order"]["otp"]},
        )
        self.assertEqual(delivered.status_code, 200)
        self.assertEqual(delivered.get_json()["order"]["status"], "Delivered")
        self.assertEqual(delivered.get_json()["delivery_commission"], 30)

        # 4. Delivery Insights & Calendar reports
        del_ins = self.client.get("/api/delivery/insights")
        self.assertEqual(del_ins.status_code, 200)
        di = del_ins.get_json()
        self.assertGreaterEqual(di["daily_earnings"]["total_commission"], 30)
        self.assertGreaterEqual(di["counts"]["delivered"], 1)

        del_cal = self.client.get("/api/reports/calendar?scope=delivery")
        self.assertEqual(del_cal.status_code, 200)
        self.assertGreaterEqual(del_cal.get_json()["period_summaries"]["monthly"]["orders_count"], 1)

        # 5. Customer chats & submits both Food + Delivery review, verified in Admin Insights
        self.client.post("/api/auth/logout")
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        msgs = self.client.get("/api/chat/messages?orderId=%23GK9980")
        self.assertEqual(msgs.status_code, 200)
        self.assertEqual(len(msgs.get_json()["messages"]), 3)

        rev = self.client.post(
            "/api/sync",
            json={
                "action": "submit_review",
                "orderId": "#GK9980",
                "rating": 5,
                "comment": "Delicious idlis!",
                "deliveryRating": 5,
                "deliveryComment": "Fast doorstep dropoff by Arun!",
            },
        )
        self.assertEqual(rev.status_code, 201)
        self.assertEqual(rev.get_json()["review"]["delivery_rating"], 5.0)

        self.client.post("/api/auth/logout")
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        adm = self.client.get("/api/admin/insights").get_json()
        self.assertIn("delivery_performance", adm)
        self.assertGreaterEqual(adm["delivery_performance"]["completed_deliveries"], 1)
        self.assertGreater(adm["delivery_performance"]["total_delivery_commission"], 0)

        # Verify Delivery UI components in HTML
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for elem_id in ("deliveryOrdersList", "deliveryChargesList", "delChatMessagesList", "deliveryEarningsChart", "deliveryCalendarGrid", "adminDeliveryPerfList"):
            self.assertIn(elem_id, html)

    def test_20_admin_centralized_monitoring_and_rbac(self) -> None:
        # Customer cannot access chef/delivery/admin endpoints
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        self.assertEqual(self.client.get("/api/admin/overview").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/insights").status_code, 403)
        self.assertEqual(self.client.get("/api/chef/insights").status_code, 403)
        self.assertEqual(self.client.get("/api/delivery/insights").status_code, 403)
        self.client.post("/api/auth/logout")

        # Admin logs in using Name + Password on the common login form and accesses all monitoring data
        adm_login = self.client.post(
            "/api/auth/login",
            json={"role": "admin", "username": "Emerald Heights Admin", "password": "Admin@123"},
        )
        self.assertEqual(adm_login.status_code, 200)
        self.assertEqual(adm_login.get_json()["user"]["role"], "admin")

        boot = self.client.get("/api/bootstrap").get_json()
        self.assertIn("customers", boot["adminOverview"])
        self.assertGreaterEqual(len(boot["adminOverview"]["customers"]), 2)
        self.assertGreaterEqual(len(boot["adminOverview"]["chefs"]), 3)
        self.assertGreaterEqual(len(boot["adminOverview"]["deliveryPartners"]), 1)
        self.assertIsNotNone(boot["chefInsights"])
        self.assertIsNotNone(boot["deliveryInsights"])
        self.assertIsNotNone(boot["adminInsights"])

    def test_21_admin_login_session_persistence_logo_and_ai_image_generation(self) -> None:
        # 1. Legacy database missing username fields & missing admin account recovers cleanly
        self.dbm.collection("users").delete_many({"role": "admin"})
        self.dbm.collection("users").update_one(
            {"email": "ananya@emeraldheights.in"},
            {"$set": {"username": None}},
        )
        recovered_app = create_app(db_manager=self.dbm)
        recovered_app.config["TESTING"] = True
        rec_client = recovered_app.test_client()

        bad_login = rec_client.post(
            "/api/auth/login",
            json={"role": "admin", "username": "admin", "password": "wrong-password"},
        )
        self.assertEqual(bad_login.status_code, 401)
        # Generic message: does not reveal whether the account or the password was wrong
        self.assertIn("Invalid sign-in details", bad_login.get_json()["error"])

        ok_login = rec_client.post(
            "/api/auth/login",
            json={"role": "admin", "username": "admin", "password": "Admin@123"},
        )
        self.assertEqual(ok_login.status_code, 200)
        self.assertEqual(ok_login.get_json()["user"]["role"], "admin")

        me_res = rec_client.get("/api/auth/me")
        self.assertEqual(me_res.status_code, 200)
        self.assertEqual(me_res.get_json()["user"]["role"], "admin")

        boot_res = rec_client.get("/api/bootstrap")
        self.assertEqual(boot_res.status_code, 200)
        self.assertEqual(boot_res.get_json()["sessionUser"]["role"], "admin")

        out_res = rec_client.post("/api/auth/logout")
        self.assertEqual(out_res.status_code, 200)
        self.assertEqual(rec_client.get("/api/auth/me").status_code, 401)
        self.assertIsNone(rec_client.get("/api/bootstrap").get_json()["sessionUser"])

        # Customer username backfill still works
        cust_ok = rec_client.post(
            "/api/auth/login",
            json={"role": "customer", "username": "ananya", "password": "customer123"},
        )
        self.assertEqual(cust_ok.status_code, 200)

        # 2. Security & official branding assertions in served HTML & JS
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertNotIn("Admin@123", html)
        self.assertNotIn("REALISTIC_FOOD_RULES", html)
        self.assertIn("/static/images/gck-logo.jpg", html)
        self.assertIn("gck-login-photo-panel", html)
        self.assertIn("Homemade Food, Right Around Your Community.", html)
        self.assertIn("#1F4D3A", html)
        self.assertIn("#FFFFFF", html)
        self.assertIn("#1B1F1A", html)
        self.assertIn("#E7F0EA", html)
        self.assertNotIn("#0B1F3A", html)
        self.assertNotIn("#176B52", html)
        for sidebar_id in ("customerSidebarNav", "chefSidebarNav", "deliverySidebarNav", "adminSidebarNav"):
            self.assertIn(f'id="{sidebar_id}"', html)
        self.assertIn('id="toggleLoginPasswordBtn"', html)
        self.assertIn("toggleLoginPasswordVisibility", html)
        self.assertIn('id="loginErrorAlert"', html)
        self.assertIn('id="generateFoodImgBtn"', html)
        self.assertIn('id="dishDescription"', html)

        logo_resp = self.client.get("/static/images/gck-logo.jpg")
        self.assertEqual(logo_resp.status_code, 200)
        logo_resp.close()

        sync_resp = self.client.get("/backend_sync.js")
        sync_js = sync_resp.get_data(as_text=True)
        sync_resp.close()
        self.assertIn("bootstrapFromBackend(true)", sync_js)

        # 3. Chef AI Food Image Generation & Manual Upload + Dish Persistence
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")

        with patch.dict(os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "OPENAI_API_KEY": "", "HF_TOKEN": "", "HUGGINGFACE_API_KEY": ""}, clear=False):
            unconfigured = self.client.post(
                "/api/chef/generate-food-image",
                json={"name": "Crispy Rava Masala Dosa", "category": "Breakfast", "diet": "Veg"},
            )
            self.assertEqual(unconfigured.status_code, 503)
            self.assertTrue(unconfigured.get_json()["configuration_required"])

        fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
        created_files = []
        try:
            with patch("app._generate_food_image_bytes", return_value=(fake_png, "png", "gemini-imagen-3")):
                gen_res = self.client.post(
                    "/api/chef/generate-food-image",
                    json={"name": "Bisibele Bath", "description": "Hot lentil rice with cashews", "category": "Lunch", "diet": "Veg"},
                )
            self.assertEqual(gen_res.status_code, 200)
            gen_json = gen_res.get_json()
            self.assertTrue(gen_json["image_url"].startswith("/static/uploads/dishes/dish_bisibele-bath_"))
            created_files.append(os.path.join(os.path.dirname(__file__), gen_json["image_url"].lstrip("/")))

            served_img = self.client.get(gen_json["image_url"])
            self.assertEqual(served_img.status_code, 200)
            served_img.close()

            pub_res = self.client.post(
                "/api/sync",
                json={
                    "action": "publish_dish",
                    "dish": {
                        "name": "Bisibele Bath",
                        "description": "Hot lentil rice with cashews",
                        "category": "Lunch",
                        "diet": "Veg",
                        "price": 135,
                        "availableQty": 12,
                        "img": gen_json["image_url"],
                    },
                },
            )
            self.assertEqual(pub_res.status_code, 201)
            self.assertEqual(pub_res.get_json()["dish"]["img"], gen_json["image_url"])

            # Verify persisted dish image reloads cleanly on Customer bootstrap
            self.client.post("/api/auth/logout")
            self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
            reloaded = self.client.get("/api/bootstrap").get_json()["dishes"]
            matched = next((d for d in reloaded if d["name"] == "Bisibele Bath"), None)
            self.assertIsNotNone(matched)
            self.assertEqual(matched["img"], gen_json["image_url"])
            self.assertEqual(matched["description"], "Hot lentil rice with cashews")

            # Verify manual dish image upload works for Chef
            self.client.post("/api/auth/logout")
            self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
            up_res = self.client.post(
                "/api/chef/upload-food-image",
                data={"name": "Mysore Pak", "image": (io.BytesIO(fake_png), "mysore_pak.png")},
                content_type="multipart/form-data",
            )
            self.assertEqual(up_res.status_code, 200)
            up_url = up_res.get_json()["image_url"]
            self.assertTrue(up_url.startswith("/static/uploads/dishes/dish_mysore-pak_"))
            created_files.append(os.path.join(os.path.dirname(__file__), up_url.lstrip("/")))
        finally:
            for fpath in created_files:
                if os.path.exists(fpath):
                    os.remove(fpath)

    def test_22_admin_9_sections_live_analytics_and_chef_subscriptions(self) -> None:
        import hashlib
        import hmac
        from datetime import datetime, timedelta, timezone

        # 1. Verify HTML has all 9 Admin sections, clean sidebar (no duplicate Switch Live Module),
        #    elegant 8-color chart palette, and Home Chef Subscriptions tab/pane
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertNotIn("Switch Live Module", html)
        for sec_id in (
            "admin-sec-overview", "admin-sec-customers", "admin-sec-chefs",
            "admin-sec-delivery", "admin-sec-food", "admin-sec-orders",
            "admin-sec-subscriptions", "admin-sec-revenue", "admin-sec-ratings",
        ):
            self.assertIn(f'id="{sec_id}"', html)
        for col in ("#1F4D3A", "#FBFAF6", "#FFFFFF", "#1B1F1A", "#D9622B", "#F4B860", "#E7F0EA"):
            self.assertIn(col, html)
        for forbidden in ("#0B1F3A", "#1E4E79", "#3B6E9C", "#172B45", "#176B52", "#D5B779", "Luxury Navy", "#0F3D2E"):
            self.assertNotIn(forbidden, html)
        for elem_id in (
            "chef-subscriptions-pane", "tab-chef-subscriptions", "chef-profile-pane",
            "adminSubscriptionsTable", "adminSubPlanConfigForm",
            "adminOverviewAlertsPanel", "adminCustomerSubsTable",
            "adminRevenueLedgerTable", "adminRatingsSummaryBanner",
        ):
            self.assertIn(f'id="{elem_id}"', html)
        self.assertNotIn("chef-calendar-pane", html)

        # 2. Subscription prices start unconfigured (no invented prices) -> checkout blocked until Admin configures prices
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        unconfigured_chk = self.client.post("/api/chef/subscriptions/checkout", json={"package_id": "weekly"})
        self.assertEqual(unconfigured_chk.status_code, 400)
        self.assertTrue(unconfigured_chk.get_json()["price_not_configured"])
        self.client.post("/api/auth/logout")

        # 3. Admin configures Weekly (7d) & Monthly (30d) package prices in MongoDB
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        cfg_res = self.client.post(
            "/api/admin/subscriptions/plans",
            json={"weekly_price": 299, "monthly_price": 999},
        )
        self.assertEqual(cfg_res.status_code, 200)
        plans = {p["package_id"]: p for p in cfg_res.get_json()["plans"]}
        self.assertEqual(plans["weekly"]["price"], 299)
        self.assertEqual(plans["weekly"]["duration_days"], 7)
        self.assertEqual(plans["monthly"]["price"], 999)
        self.assertEqual(plans["monthly"]["duration_days"], 30)
        self.client.post("/api/auth/logout")

        # 4. Home Chef creates Pending Payment subscription & confirms via manual ref (must stay Pending Payment until verified)
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        chk_res = self.client.post("/api/chef/subscriptions/checkout", json={"package_id": "weekly"})
        self.assertEqual(chk_res.status_code, 201)
        sub1 = chk_res.get_json()["subscription"]
        self.assertEqual(sub1["payment_status"], "Pending Payment")
        self.assertEqual(sub1["subscription_status"], "Pending Payment")

        submit_ref = self.client.post(
            "/api/chef/subscriptions/confirm-payment",
            json={"subscription_id": sub1["subscription_id"], "transaction_reference": "UTR99887766"},
        )
        self.assertEqual(submit_ref.status_code, 202)
        self.assertEqual(submit_ref.get_json()["subscription"]["subscription_status"], "Pending Payment")
        self.assertEqual(submit_ref.get_json()["subscription"]["payment_status"], "Pending Payment")

        # 5. Verified Razorpay HMAC signature activates Monthly Plan immediately
        with patch.dict(os.environ, {"RAZORPAY_KEY_ID": "rzp_test_key", "RAZORPAY_KEY_SECRET": "rzp_test_secret"}, clear=False):
            with patch("app._http_json_post", return_value=b'{"id":"order_rzp_123"}'):
                chk_rzp = self.client.post("/api/chef/subscriptions/checkout", json={"package_id": "monthly"})
            self.assertEqual(chk_rzp.status_code, 201)
            sub2 = chk_rzp.get_json()["subscription"]
            self.assertEqual(sub2["gateway_order_id"], "order_rzp_123")

            bad_sig = self.client.post(
                "/api/chef/subscriptions/confirm-payment",
                json={
                    "subscription_id": sub2["subscription_id"],
                    "razorpay_order_id": "order_rzp_123",
                    "razorpay_payment_id": "pay_rzp_999",
                    "razorpay_signature": "invalid-signature",
                },
            )
            self.assertEqual(bad_sig.status_code, 400)

            valid_sig = hmac.new(b"rzp_test_secret", b"order_rzp_123|pay_rzp_999", hashlib.sha256).hexdigest()
            ok_rzp = self.client.post(
                "/api/chef/subscriptions/confirm-payment",
                json={
                    "subscription_id": sub2["subscription_id"],
                    "razorpay_order_id": "order_rzp_123",
                    "razorpay_payment_id": "pay_rzp_999",
                    "razorpay_signature": valid_sig,
                },
            )
            self.assertEqual(ok_rzp.status_code, 200)
            ok_sub2 = ok_rzp.get_json()["subscription"]
            self.assertEqual(ok_sub2["payment_status"], "Paid")
            self.assertEqual(ok_sub2["subscription_status"], "Active")
            self.assertGreaterEqual(ok_sub2["remaining_days"], 29)
        self.client.post("/api/auth/logout")

        # 6. Admin verifies sub1 payment, checks live filtering + live Admin analytics sections
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        ver_res = self.client.post(
            f"/api/admin/subscriptions/{sub1['subscription_id']}/verify-payment",
            json={"decision": "approve"},
        )
        self.assertEqual(ver_res.status_code, 200)
        self.assertEqual(ver_res.get_json()["subscription"]["subscription_status"], "Active")

        # Simulate sub1 approaching expiry (1 day left) -> Expiring Soon + triggers expiry notification
        soon_exp = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        self.dbm.collection("chef_subscriptions").update_one(
            {"subscription_id": sub1["subscription_id"]},
            {"$set": {"expiry_date": soon_exp, "expiry_notified": False}},
        )

        admin_subs = self.client.get("/api/admin/subscriptions?plan=weekly").get_json()
        self.assertEqual(len(admin_subs["subscriptions"]), 1)
        self.assertEqual(admin_subs["subscriptions"][0]["subscription_status"], "Expiring Soon")
        self.assertEqual(admin_subs["total_revenue"], 1298)  # 299 + 999

        chef_notice = self.dbm.collection("notifications").find_one({
            "recipient_email": "priya.chef@emeraldheights.in",
            "title": "Weekly Plan Expiring Soon",
        })
        self.assertIsNotNone(chef_notice)

        # Verify live Admin analytics payload has all module-wise blocks computed from DB
        insights = self.client.get("/api/admin/insights").get_json()
        for key in (
            "summary", "customer_analytics", "chef_analytics", "delivery_analytics",
            "food_analytics", "order_analytics", "revenue_analytics",
            "subscription_analytics", "ratings_analytics",
        ):
            self.assertIn(key, insights)
        self.assertEqual(insights["subscription_analytics"]["total_revenue"], 1298)
        self.assertEqual(insights["subscription_analytics"]["weekly_count"], 1)
        self.assertEqual(insights["subscription_analytics"]["monthly_count"], 1)
        self.assertIn("details", insights["customer_analytics"])
        self.assertIn("partner_details", insights["delivery_analytics"])
        self.assertIn("avg_order_value", insights["revenue_analytics"])

    def test_23_healthy_food_categories_login_logo_whatsapp_support_and_menu_landing(self):
        self.dbm.seed_legacy_demo_data_for_tests()
        # 1. Verify HTML & JS structure for new enhancements:
        #    - Exact uploaded logo in login panel (no food photo overlay)
        #    - Search bar on top of Food Menu page + Healthy Food 5 categories + Benefits modal
        #    - WhatsApp-style customer support chatbox & direct menu landing redirect
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertIn("gck-login-logo-showcase", html)
        self.assertIn('class="gck-login-logo-img"', html)
        self.assertIn('id="menuSearchInput"', html)
        self.assertIn('id="menuSeasonalBannerMount"', html)
        self.assertIn('id="menuHealthyAnchor"', html)
        self.assertIn('id="healthyBenefitsModal"', html)
        self.assertIn('id="adminSupportChatInbox"', html)
        self.assertIn('id="floatingChatHeaderName"', html)
        self.assertIn('value="customer_support"', html)
        for cat in ("Healthy Breakfast", "Healthy Lunch", "Healthy Drinks", "Protein Snacks", "Protein-Rich Foods"):
            self.assertIn(cat, html)

        sync_resp = self.client.get("/backend_sync.js")
        sync_js = sync_resp.get_data(as_text=True)
        sync_resp.close()
        # Login/reload go to openRoleHome(): customers land on the menu, other roles on their own portal.
        self.assertIn("openRoleHome();", sync_js)
        self.assertIn('} else if (loggedInRole === "customer") {\n        navigateCustomerPage("menu");', html)

        # 2. Verify all 5 Healthy Food categories are persisted in DB with nutritional & benefits metadata
        boot_dishes = self.client.get("/api/dishes").get_json()["dishes"]
        healthy = [d for d in boot_dishes if d.get("is_healthy")]
        subcats = {d.get("healthy_subcategory") for d in healthy}
        self.assertEqual(
            subcats,
            {"Healthy Breakfast", "Healthy Lunch", "Healthy Drinks", "Protein Snacks", "Protein-Rich Foods"},
        )
        for hd in healthy:
            self.assertTrue(len(hd.get("ingredients") or []) > 0)
            self.assertTrue(len(hd.get("health_benefits") or []) > 0)
            self.assertIn("protein", hd.get("nutrition") or {})

        # 3. Customer logs in -> adds Healthy Dish (204) to cart -> places order -> Admin & DB reflect order
        self.assertEqual(self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123").status_code, 200)
        cart_res = self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 204, "qty": 1}]})
        self.assertEqual(cart_res.status_code, 200)
        order_res = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 204, "qty": 1}],
                "order": {
                    "id": "#GK9991",
                    "itemsSummary": "Herb-Grilled Chicken & Brown Rice Bowl x 1",
                    "chefName": "Zoya's Spice Box",
                    "total": 210,
                    "paymentMethod": "UPI",
                },
            },
        )
        self.assertEqual(order_res.status_code, 201)

        # 4. Customer sends support message to Admin via WhatsApp-style customer_support channel
        sup_send = self.client.post(
            "/api/sync",
            json={
                "action": "send_chat_message",
                "orderId": "SUPPORT",
                "channel": "customer_support",
                "message": "Hi Support, can I schedule my Healthy Lunch for 1 PM?",
            },
        )
        self.assertEqual(sup_send.status_code, 201)
        self.assertEqual(sup_send.get_json()["chatMessage"]["channel"], "customer_support")
        self.client.post("/api/auth/logout")

        # 5. Admin logs in, sees healthy order and replies to Customer support message
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        adm_boot = self.client.get("/api/bootstrap").get_json()
        self.assertTrue(any(o["id"] == "#GK9991" for o in adm_boot["orders"]))
        adm_reply = self.client.post(
            "/api/sync",
            json={
                "action": "send_chat_message",
                "orderId": "SUPPORT",
                "channel": "customer_support",
                "recipientEmail": "ananya@emeraldheights.in",
                "message": "Yes Ananya, we have scheduled your lunch delivery for 1 PM!",
            },
        )
        self.assertEqual(adm_reply.status_code, 201)

        sup_msgs = self.client.get("/api/chat/messages?channel=customer_support").get_json()["messages"]
        self.assertTrue(any("1 PM" in m["message"] and m["sender_role"] == "admin" for m in sup_msgs))

    def test_24_all_15_scenarios_manual_food_privacy_chat_analytics_feedback(self) -> None:
        # Scenario 1: Fresh app serves the curated 27-item menu & clean UI baselines
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertIn("let dishes = [];", html)
        self.assertIn("let orders = [];", html)
        self.assertIn("let chatMessages = [];", html)
        self.assertIn("chefFoodPerfTableBody", html)
        self.assertIn("chkSpecialInstructions", html)
        self.dbm.collection("food_items").delete_many({})
        self.dbm.collection("food_inventory").delete_many({})
        self.assertEqual(self.client.get("/api/dishes").get_json()["dishes"], [])
        self.assertEqual(self.client.get("/api/bootstrap").get_json()["dishes"], [])

        # Scenario 2 & 3: Chef manually adds Idly (Normal, Published), Veg Meals (Draft/Unpublished), and Millet Pongal (Healthy, Published)
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        idly_res = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": 5001,
                    "name": "Idly",
                    "food_type": "Normal",
                    "category": "Breakfast",
                    "diet": "Veg",
                    "price": 45,
                    "availableQty": 10,
                    "maxDailyQty": 10,
                    "prep_time": "15 mins",
                    "ingredients": ["Rice", "Urad Dal"],
                    "published": True,
                    "acceptPreorder": False,
                },
            },
        )
        self.assertEqual(idly_res.status_code, 201)

        draft_res = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": 5002,
                    "name": "Veg Meals",
                    "food_type": "Normal",
                    "category": "Lunch",
                    "diet": "Veg",
                    "price": 120,
                    "availableQty": 8,
                    "published": False,
                    "acceptPreorder": False,
                },
            },
        )
        self.assertEqual(draft_res.status_code, 201)

        healthy_res = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": 5003,
                    "name": "Millet Pongal",
                    "food_type": "Healthy",
                    "category": "Healthy Breakfast",
                    "diet": "Veg",
                    "price": 80,
                    "availableQty": 5,
                    "maxDailyQty": 5,
                    "ingredients": ["Foxtail Millet", "Moong Dal"],
                    "nutrition": {"calories": "290 kcal", "protein": "11g"},
                    "health_benefits": ["Low glycemic homemade breakfast"],
                    "published": True,
                    "acceptPreorder": False,
                },
            },
        )
        self.assertEqual(healthy_res.status_code, 201)

        # Scenario 7 part A: Chef cannot message Delivery Partner directly
        chef_to_del = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "GENERAL", "channel": "delivery_chef", "message": "Hello delivery"},
        )
        self.assertEqual(chef_to_del.status_code, 403)
        self.client.post("/api/auth/logout")

        # Customer sees ONLY published dishes (Idly & Millet Pongal, NOT unpublished Veg Meals)
        self.assertEqual(self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123").status_code, 200)
        cust_boot = self.client.get("/api/bootstrap").get_json()
        vis_names = {d["name"] for d in cust_boot["dishes"]}
        self.assertEqual(vis_names, {"Idly", "Millet Pongal"})
        # Scenario 14: Customer Profile privacy exposes only name & preferences, never phone/email/flat PII
        self.assertEqual(cust_boot["customerProfile"]["name"], "Ananya Sharma")
        self.assertNotIn("phone", cust_boot["customerProfile"])
        self.assertNotIn("email", cust_boot["customerProfile"])

        # Ordering unpublished Veg Meals fails with 400
        unpub_order = self.client.post(
            "/api/sync",
            json={"action": "place_order", "cart": [{"id": 5002, "qty": 1}], "order": {"id": "#GK5000", "total": 120, "paymentMethod": "UPI"}},
        )
        self.assertEqual(unpub_order.status_code, 400)

        # Scenario 5: Customer A places order for 4x Idly with Special Instructions -> always "Order Placed"
        ord_res = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": 5001, "qty": 4}],
                "order": {
                    "id": "#GK5001",
                    "total": 180,
                    "paymentMethod": "UPI",
                    "customerAddress": "Block B, Flat B-402",
                    "special_instructions": "Less spicy chutney please",
                    "status": "Food Ready for Delivery",  # attempt override -> backend must still enforce "Order Placed"!
                },
            },
        )
        self.assertEqual(ord_res.status_code, 201)
        saved_ord = ord_res.get_json()["order"]
        self.assertEqual(saved_ord["status"], "Order Placed")
        self.assertEqual(saved_ord["special_instructions"], "Less spicy chutney please")
        self.assertTrue(bool(saved_ord.get("order_date")) and bool(saved_ord.get("order_time")))

        # Scenario 4: Ordering remaining stock out of range blocked; setting stock to 0 marks unavailable & blocks order
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        zero_res = self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": 5003, "availableQty": 0, "acceptPreorder": False},
        )
        self.assertEqual(zero_res.status_code, 200)
        self.assertFalse(zero_res.get_json()["available"])

        # Scenario 6: Chef manually clicks Accept Order on #GK5001 -> synced across modules
        acc_res = self.client.post(
            "/api/sync",
            json={"action": "chef_order_decision", "orderId": "#GK5001", "decision": "approve"},
        )
        self.assertEqual(acc_res.status_code, 200)
        self.assertEqual(acc_res.get_json()["status"], "Order Accepted by Home Chef")

        # Scenario 11 & 12: Real DB sales % math: 4 sold out of 10 prepared on Idly -> 40.0% Sales, 60.0% Unsold
        chef_ins = self.client.get("/api/chef/insights").get_json()
        idly_perf = next(p for p in chef_ins["food_performance"] if p["dish_name"] == "Idly")
        self.assertEqual(idly_perf["prepared_qty"], 10)
        self.assertEqual(idly_perf["sold_qty"], 4)
        self.assertEqual(idly_perf["remaining_qty"], 6)
        self.assertEqual(idly_perf["sales_pct"], 40.0)
        self.assertEqual(idly_perf["unsold_pct"], 60.0)
        self.assertEqual(idly_perf["performance_status"], "Medium Sales")
        self.client.post("/api/auth/logout")

        # Customer A cannot order zero-stock Millet Pongal
        self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123")
        zero_ord = self.client.post(
            "/api/sync",
            json={"action": "place_order", "cart": [{"id": 5003, "qty": 1}], "order": {"id": "#GK5002", "total": 80, "paymentMethod": "UPI"}},
        )
        self.assertEqual(zero_ord.status_code, 400)

        # Scenario 8, 9, 10: Customer A vs Customer B Chat Isolation + Display/History clear
        self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": "#GK5001", "channel": "customer_chef", "message": "Secret note from Customer A"})
        # Scenario 13: Separate Chef Food Review vs Delivery Feedback
        rev_res = self.client.post(
            "/api/sync",
            json={
                "action": "submit_review",
                "orderId": "#GK5001",
                "dishName": "Idly",
                "chefName": "Priya's Home Kitchen",
                "rating": 5,
                "foodQualityRating": 5,
                "tasteRating": 5,
                "packagingRating": 4,
                "comment": "Soft homemade idlis!",
                "deliveryRating": 4,
                "deliveryBehaviourRating": 5,
                "deliveryPackagingRating": 4,
                "deliveryComment": "Quick polite doorstep drop.",
            },
        )
        self.assertEqual(rev_res.status_code, 201)
        self.client.post("/api/auth/logout")

        # Register & login Customer B -> Customer B MUST NOT see Customer A's chat messages!
        reg_b = self.client.post(
            "/api/auth/register",
            json={"role": "customer", "name": "Karthik", "email": "karthik@emeraldheights.in", "block": "Block C", "flat_no": "C-102", "password": "user123"},
        )
        self.assertEqual(reg_b.status_code, 201)
        self._login("customer", "karthik@emeraldheights.in", "C-102", "user123")
        self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": "GENERAL", "channel": "customer_chef", "message": "Private hello from Customer B"})
        b_msgs = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertTrue(any("Customer B" in m["message"] for m in b_msgs))
        self.assertFalse(any("Customer A" in m["message"] for m in b_msgs))
        self.client.post("/api/auth/logout")

        # Delivery Partner can chat with Chef (`delivery_chef`) AND see ONLY delivery feedback
        self._login("delivery", "arun.delivery@emeraldheights.in", "Ground Floor", "delivery123")
        del_to_chef = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#GK5001", "channel": "delivery_chef", "message": "Arriving for pickup at A-204"},
        )
        self.assertEqual(del_to_chef.status_code, 201)
        del_boot = self.client.get("/api/bootstrap").get_json()
        self.assertTrue(all(r.get("delivery_rating") is not None for r in del_boot["reviews"]))
        self.client.post("/api/auth/logout")

        # Scenario 15: Admin Monitoring reflects exact real totals
        self._login("admin", "admin@emeraldheights.in", "Admin-01", "Admin@123")
        adm_ins = self.client.get("/api/admin/insights").get_json()
        self.assertEqual(adm_ins["summary"]["total_orders"], 1)
        self.assertEqual(adm_ins["summary"]["accepted_orders"], 1)
        self.assertEqual(adm_ins["summary"]["published_dishes"], 2)
        self.assertEqual(adm_ins["summary"]["unpublished_dishes"], 1)
        self.assertEqual(adm_ins["summary"]["healthy_dishes_count"], 1)
        self.assertEqual(adm_ins["summary"]["normal_dishes_count"], 2)

    def test_25_final_modifications_ai_dish_images_chat_peer_avatar_and_large_login_logo(self) -> None:
        # 1. Verify larger login logo CSS/HTML and confirmation-gated AI image flow
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertIn("width: 390px;", html)
        self.assertIn("/static/images/gck-logo.jpg", html)
        self.assertIn('id="floatingChatBrandTitle"', html)
        self.assertIn('id="chefPublishConfirmBar"', html)
        self.assertIn('id="confirmPublishDishBtn"', html)
        self.assertIn('id="chefChatPeerAvatar"', html)
        self.assertIn('id="delChatPeerAvatar"', html)
        self.dbm.collection("food_items").delete_many({})
        self.dbm.collection("food_inventory").delete_many({})
        self.assertEqual(self.client.get("/api/dishes").get_json()["dishes"], [])

        sync_resp = self.client.get("/backend_sync.js")
        sync_js = sync_resp.get_data(as_text=True)
        sync_resp.close()
        self.assertIn("generateDishImageFromAI(false)", sync_js)
        self.assertIn("chatCustomerPeers", sync_js)

        # 2. Customer updates profile picture & login still preserves auth & redirects cleanly
        self.assertEqual(self._login("customer", "ananya@emeraldheights.in", "B-402", "customer123").status_code, 200)
        pic_url = "/static/uploads/dishes/ananya-avatar.png"
        prof = self.client.patch("/api/customer/profile", json={"name": "Ananya Sharma", "profile_picture": pic_url})
        self.assertEqual(prof.status_code, 200)
        c_boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(c_boot["customerProfile"]["name"], "Ananya Sharma")
        self.assertEqual(c_boot["customerProfile"]["profile_picture"], pic_url)
        self.assertEqual(c_boot["chatCustomerPeers"], {})

        # Customer sends chat message for Chef & Delivery Partner
        self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": "GENERAL", "channel": "customer_chef", "message": "Hi Chef, please add less oil."})
        self.client.post("/api/auth/logout")

        # 3. Chef logs in: sees Ananya's actual name & profile picture in chatCustomerPeers & chatMessages
        self.assertEqual(self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123").status_code, 200)
        chef_boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(chef_boot["chatCustomerPeers"]["ananya@emeraldheights.in"]["name"], "Ananya Sharma")
        self.assertEqual(chef_boot["chatCustomerPeers"]["ananya@emeraldheights.in"]["profile_picture"], pic_url)
        chef_msg = next(m for m in chef_boot["chatMessages"] if "less oil" in m["message"])
        self.assertEqual(chef_msg["customer_name"], "Ananya Sharma")
        self.assertEqual(chef_msg["customer_avatar"], pic_url)

        # 4. Chef generates realistic images for Idly and Dosai (plus Regenerate), then explicitly publishes them
        fake_png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
        created_files = []
        try:
            with patch("app._generate_food_image_bytes", return_value=(fake_png, "png", "gemini-imagen-3")):
                idly_img_res = self.client.post("/api/chef/generate-food-image", json={"name": "Idly", "category": "Breakfast", "diet": "Veg"})
                dosai_img_res = self.client.post("/api/chef/generate-food-image", json={"name": "Dosai", "category": "Breakfast", "diet": "Veg"})
                regen_dosai_res = self.client.post("/api/chef/generate-food-image", json={"name": "Dosai", "category": "Breakfast", "diet": "Veg", "regenerate": True})
            self.assertEqual(idly_img_res.status_code, 200)
            self.assertEqual(dosai_img_res.status_code, 200)
            self.assertEqual(regen_dosai_res.status_code, 200)
            idly_url = idly_img_res.get_json()["image_url"]
            dosai_url = regen_dosai_res.get_json()["image_url"]
            self.assertIn("dish_idly_", idly_url)
            self.assertIn("dish_dosai_", dosai_url)
            self.assertNotEqual(dosai_img_res.get_json()["image_url"], dosai_url)
            created_files.extend([
                os.path.join(os.path.dirname(__file__), idly_url.lstrip("/")),
                os.path.join(os.path.dirname(__file__), dosai_img_res.get_json()["image_url"].lstrip("/")),
                os.path.join(os.path.dirname(__file__), dosai_url.lstrip("/")),
            ])

            # Confirm & publish Idly (published=True) and leave Dosai as draft (published=False)
            self.assertEqual(self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 6001, "name": "Idly", "category": "Breakfast", "food_type": "Normal", "diet": "Veg", "price": 50, "availableQty": 10, "published": True, "img": idly_url}}).status_code, 201)
            self.assertEqual(self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 6002, "name": "Dosai", "category": "Breakfast", "food_type": "Normal", "diet": "Veg", "price": 70, "availableQty": 8, "published": False, "img": dosai_url}}).status_code, 201)
            self.client.post("/api/auth/logout")

            # Customer sees ONLY confirmed published Idly with its generated image, NOT draft Dosai
            cust_dishes = self.client.get("/api/dishes").get_json()["dishes"]
            self.assertEqual([d["name"] for d in cust_dishes], ["Idly"])
            self.assertEqual(cust_dishes[0]["img"], idly_url)
        finally:
            for fp in created_files:
                if os.path.exists(fp):
                    os.remove(fp)

    def test_26_curated_27_menu_categories_auto_mapping_and_realistic_images(self) -> None:
        # 1. Verify exact 27 curated dishes on default startup (no additional dishes beyond the list)
        dishes = self.client.get("/api/dishes").get_json()["dishes"]
        self.assertEqual(len(dishes), 27)

        expected = {
            ("Normal Foods", "Breakfast"): {"Idly", "Dosai", "Poori", "Chapathi", "Pongal"},
            ("Normal Foods", "Lunch"): {"Veg Meals", "Non-Veg Meals", "Lemon Rice", "Tomato Rice", "Curd Rice", "Chicken Biryani", "Mutton Biryani"},
            ("Normal Foods", "Dinner"): {"Parotta"},
            ("Normal Foods", "Snacks"): {"Samosa", "Veg Puffs", "Egg Puffs"},
            ("Healthy Foods", "Healthy Foods"): {"Ragi Idly", "Oats Idly", "Millet Dosa", "Wheat Dosa", "Chickpea Salad", "Sprouts Salad", "Ragi Cookies", "Sprouts Chaat"},
            ("Healthy Drinks", "Healthy Drinks"): {"ABC Juice (Apple, Beetroot, Carrot)", "Lemon Juice", "Buttermilk"},
        }
        grouped = {}
        img_paths = set()
        for d in dishes:
            key = (d.get("food_type"), d.get("category"))
            grouped.setdefault(key, set()).add(d["name"])
            img_url = d.get("img", "")
            self.assertTrue(img_url.startswith("/static/images/menu/"), f"Expected local menu image for {d['name']}, got {img_url}")
            img_paths.add(img_url)
            abs_img = os.path.join(os.path.dirname(__file__), img_url.lstrip("/"))
            self.assertTrue(os.path.exists(abs_img), f"Missing image file {abs_img}")
            if d.get("food_type") in ("Healthy Foods", "Healthy Drinks"):
                self.assertTrue(len(d.get("health_benefits") or []) >= 1, f"Missing health benefits for {d['name']}")

        self.assertEqual(grouped, expected)
        self.assertEqual(len(img_paths), 27)

        # 2. Verify automatic category mapping when Chef submits dishes under mismatched category fields
        self._login("chef", "priya.chef@emeraldheights.in", "A-204", "chef123")
        p1 = self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 7001, "name": "Parotta", "food_type": "Normal", "category": "Breakfast", "price": 75, "availableQty": 5}}).get_json()["dish"]
        p2 = self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 7002, "name": "Sprouts Salad", "food_type": "Normal", "category": "Lunch", "price": 90, "availableQty": 5}}).get_json()["dish"]
        p3 = self.client.post("/api/sync", json={"action": "publish_dish", "dish": {"id": 7003, "name": "ABC Juice", "food_type": "Normal", "category": "Snacks", "price": 90, "availableQty": 5}}).get_json()["dish"]
        self.assertEqual((p1["food_type"], p1["category"]), ("Normal Foods", "Dinner"))
        self.assertEqual((p2["food_type"], p2["category"]), ("Healthy Foods", "Healthy Foods"))
        self.assertEqual((p3["food_type"], p3["category"]), ("Healthy Drinks", "Healthy Drinks"))

        # 3. Verify Customer Menu UI renders all 3 main sections & automatic category mapping
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        self.assertIn("Normal Foods", html)
        self.assertIn("Healthy Foods", html)
        self.assertIn('id="menuHealthyDrinksAnchor"', html)
        self.assertIn('id="healthyDrinksGrid"', html)
        self.assertIn("resolveDishCategoryMeta", html)

    def test_27_order_cart_nav_private_chef_chat_timestamps_and_persistent_avatars(self) -> None:
        # 1. Verify realistic human avatar files exist and are served
        for fname in ("female_1.jpg", "female_2.jpg", "female_3.jpg", "male_1.jpg", "male_2.jpg", "male_3.jpg"):
            fpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "images", "avatars", fname)
            self.assertTrue(os.path.isfile(fpath), f"Missing portrait file: {fpath}")
            self.assertGreater(os.path.getsize(fpath), 5000, f"Portrait too small: {fname}")
            resp = self.client.get(f"/static/images/avatars/{fname}")
            self.assertEqual(resp.status_code, 200)
            resp.close()

        # 2. Verify UI elements: separate Orders & Cart buttons, Cart navigation on addToCartOnly, avatars, chat date/time & transitions
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        # The separate "My Orders" header pill was removed (the sidebar has Order History); the cart stays.
        self.assertNotIn('id="navOrdersBtn"', html)
        for token in (
            'id="navCartBtn"',
            'id="navProfileAvatar"',
            'id="delHeaderAvatar"',
            'id="floatingChatChefSelect"',
            'class="nc-wa-date-divider"',
            "nc-icon-pop",
            "formatChatDateTime",
            "navigateCustomerPage(\"cart\")",
        ):
            self.assertIn(token, html)

        # 3. Verify gender-matched realistic human portrait assignment & persistence across re-login
        c_login = self.client.post("/api/auth/login", json={"role": "customer", "username": "ananya", "password": "customer123"})
        self.assertEqual(c_login.status_code, 200)
        ananya_pic = c_login.get_json()["user"]["profile_picture"]
        self.assertIn("/static/images/avatars/female_", ananya_pic)

        c_login_2 = self.client.post("/api/auth/login", json={"role": "customer", "username": "ananya", "password": "customer123"})
        self.assertEqual(c_login_2.get_json()["user"]["profile_picture"], ananya_pic)

        # Send 1-to-1 private messages to two different Home Chefs (Priya & Zoya)
        m1 = self.client.post("/api/sync", json={
            "action": "send_chat_message",
            "orderId": "GENERAL",
            "channel": "customer_chef",
            "chefEmail": "priya.chef@emeraldheights.in",
            "chefName": "Priya's Home Kitchen",
            "message": "Private note strictly for Priya Kitchen",
        })
        self.assertEqual(m1.status_code, 201)
        m1_doc = m1.get_json()["chatMessage"]
        self.assertEqual(m1_doc["sender_avatar"], ananya_pic)
        self.assertTrue(bool(m1_doc.get("created_at")))

        m2 = self.client.post("/api/sync", json={
            "action": "send_chat_message",
            "orderId": "GENERAL",
            "channel": "customer_chef",
            "chefEmail": "zoya.chef@emeraldheights.in",
            "chefName": "Zoya's Spice Box",
            "message": "Private note strictly for Zoya Kitchen",
        })
        self.assertEqual(m2.status_code, 201)

        # Customer filtering by chefEmail isolates Priya vs Zoya history cleanly
        priya_thread = self.client.get("/api/chat/messages?channel=customer_chef&chefEmail=priya.chef@emeraldheights.in").get_json()["messages"]
        self.assertTrue(any("strictly for Priya Kitchen" in m["message"] for m in priya_thread))
        self.assertFalse(any("strictly for Zoya Kitchen" in m["message"] for m in priya_thread))

        # Chef Priya login -> consistent female portrait & strict 1-to-1 isolation
        p_login = self.client.post("/api/auth/login", json={"role": "chef", "username": "priya", "password": "chef123"})
        self.assertEqual(p_login.status_code, 200)
        self.assertIn("/static/images/avatars/female_", p_login.get_json()["user"]["profile_picture"])
        p_msgs = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertTrue(any("strictly for Priya Kitchen" in m["message"] for m in p_msgs))
        self.assertFalse(any("strictly for Zoya Kitchen" in m["message"] for m in p_msgs))

        # Chef Zoya login -> consistent female portrait & strict 1-to-1 isolation
        z_login = self.client.post("/api/auth/login", json={"role": "chef", "username": "zoya", "password": "chef123"})
        self.assertEqual(z_login.status_code, 200)
        z_msgs = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertTrue(any("strictly for Zoya Kitchen" in m["message"] for m in z_msgs))
        self.assertFalse(any("strictly for Priya Kitchen" in m["message"] for m in z_msgs))

        # Delivery Partner Arun login -> male portrait & no visibility of customer_chef chat
        d_login = self.client.post("/api/auth/login", json={"role": "delivery", "username": "arun", "password": "delivery123"})
        self.assertEqual(d_login.status_code, 200)
        d_avatar = d_login.get_json()["user"]["profile_picture"]
        self.assertIn("/static/images/avatars/male_", d_avatar)
        d_boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(d_boot["deliveryState"]["partnerAvatar"], d_avatar)
        self.assertFalse(any(m.get("channel") == "customer_chef" for m in d_boot["chatMessages"]))

        # Another Customer (Rohan) -> male portrait & zero access to Ananya's messages
        r_login = self.client.post("/api/auth/login", json={"role": "customer", "username": "rohan", "password": "customer123"})
        self.assertEqual(r_login.status_code, 200)
        self.assertIn("/static/images/avatars/male_", r_login.get_json()["user"]["profile_picture"])
        r_msgs = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertFalse(any("strictly for Priya Kitchen" in m["message"] or "strictly for Zoya Kitchen" in m["message"] for m in r_msgs))

    def test_28_centralized_menu_order_conversations_rbac_and_admin_monitor(self) -> None:
        # 1. Verify UI has explicit 'My Orders' label, Drinks filter, Chef dispatch chat, and Admin monitor
        page = self.client.get("/")
        html = page.get_data(as_text=True)
        page.close()
        for token in (
            'id="custSideBtn-orders"',  # My Orders lives in the sidebar (the header duplicate was removed)
            'data-cat="Drinks"',
            'id="chefChatChannelSelect"',
            'id="adminConversationsMonitorList"',
            'month: "long"',
        ):
            self.assertIn(token, html)

        # 2. Chef Zoya adds a brand new Normal Drink / dish -> appears immediately in Customer menu
        z_login = self.client.post("/api/auth/login", json={"role": "chef", "username": "zoya", "password": "chef123"})
        self.assertEqual(z_login.status_code, 200)
        new_dish_id = 7781
        pub_res = self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": new_dish_id,
                    "name": "Zoya Rose Falooda",
                    "description": "Chilled rose milk falooda with basil seeds",
                    "food_type": "Normal",
                    "category": "Drinks",
                    "diet": "Veg",
                    "price": 110,
                    "availableQty": 8,
                    "published": True,
                    "img": "/static/images/menu/buttermilk.jpg",
                },
            },
        )
        self.assertEqual(pub_res.status_code, 201)
        self.assertEqual(pub_res.get_json()["dish"]["category"], "Drinks")

        # Chef marks another dish unavailable cleanly & verified blocked later
        unavail_dish_id = 7782
        self.client.post(
            "/api/sync",
            json={
                "action": "publish_dish",
                "dish": {
                    "id": unavail_dish_id,
                    "name": "Sold Out Halwa",
                    "food_type": "Normal",
                    "category": "Snacks",
                    "diet": "Veg",
                    "price": 90,
                    "availableQty": 3,
                    "published": True,
                    "img": "/static/images/menu/samosa.jpg",
                },
            },
        )
        self.client.post(
            "/api/sync",
            json={"action": "update_dish_stock", "dishId": unavail_dish_id, "availableQty": 0, "available": False, "acceptPreorder": False},
        )
        self.client.post("/api/auth/logout")

        # 3. Customer Ananya sees newly added Zoya Rose Falooda in menu, cannot order unavailable dish, places valid order
        a_login = self.client.post("/api/auth/login", json={"role": "customer", "username": "ananya", "password": "customer123"})
        self.assertEqual(a_login.status_code, 200)
        ananya_uid = a_login.get_json()["user"]["user_id"]
        self.assertTrue(ananya_uid.startswith("USR-"))
        boot = self.client.get("/api/bootstrap").get_json()
        self.assertTrue(any(d["id"] == new_dish_id for d in boot["dishes"]))

        bad_ord = self.client.post(
            "/api/sync",
            json={"action": "place_order", "cart": [{"id": unavail_dish_id, "qty": 1}], "order": {"id": "#ORD-BAD", "total": 90, "paymentMethod": "UPI"}},
        )
        self.assertEqual(bad_ord.status_code, 400)

        ord_res = self.client.post(
            "/api/sync",
            json={
                "action": "place_order",
                "cart": [{"id": new_dish_id, "qty": 2}],
                "order": {"id": "#ORD7781", "total": 220, "paymentMethod": "UPI"},
            },
        )
        self.assertEqual(ord_res.status_code, 201)
        ord_body = ord_res.get_json()
        self.assertEqual(ord_body["order"]["items"][0]["img"], "/static/images/menu/buttermilk.jpg")
        self.assertEqual(ord_body["order"]["items"][0]["subtotal"], 220)
        self.assertEqual(ord_body["conversation"]["order_id"], "#ORD7781")
        self.assertEqual(ord_body["conversation"]["channel"], "customer_chef")

        # Customer sends order-linked chat to Zoya -> saves sender_id, receiver_id, message_date, message_time
        msg_res = self.client.post(
            "/api/sync",
            json={
                "action": "send_chat_message",
                "orderId": "#ORD7781",
                "channel": "customer_chef",
                "message": "Hi Zoya, please pack chilled separately.",
            },
        )
        self.assertEqual(msg_res.status_code, 201)
        chat_doc = msg_res.get_json()["chatMessage"]
        self.assertEqual(chat_doc["sender_id"], ananya_uid)
        self.assertTrue(chat_doc["receiver_id"].startswith("USR-"))
        self.assertEqual(chat_doc["chef_email"], "zoya.chef@emeraldheights.in")
        self.assertTrue(bool(chat_doc.get("message_date")))
        self.assertTrue(bool(chat_doc.get("message_time")))

        # 4. Strict RBAC: unrelated Chef Priya & unrelated Customer Rohan CANNOT access #ORD7781 chat
        self.client.post("/api/auth/login", json={"role": "chef", "username": "priya", "password": "chef123"})
        priya_convs = self.client.get("/api/conversations").get_json()["conversations"]
        self.assertFalse(any(c["order_id"] == "#ORD7781" for c in priya_convs))
        priya_intrude = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "customer_chef", "message": "Snooping"},
        )
        self.assertEqual(priya_intrude.status_code, 403)

        self.client.post("/api/auth/login", json={"role": "customer", "username": "rohan", "password": "customer123"})
        rohan_intrude = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "customer_chef", "message": "Snooping"},
        )
        self.assertEqual(rohan_intrude.status_code, 403)

        # 5. Chef Zoya approves & chats; Delivery Arun accepts delivery -> enables customer_delivery & delivery_chef
        self.client.post("/api/auth/login", json={"role": "chef", "username": "zoya", "password": "chef123"})
        self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": "#ORD7781", "decision": "approve"})
        # Riders can take an order once the kitchen starts packing it.
        for step in ("Food Preparation Started", "Packing"):
            self.client.post("/api/sync", json={"action": "update_order_status", "orderId": "#ORD7781", "status": step})
        z_convs = self.client.get("/api/conversations").get_json()["conversations"]
        self.assertTrue(any(c["order_id"] == "#ORD7781" and c["channel"] == "customer_chef" for c in z_convs))

        self.client.post("/api/auth/login", json={"role": "delivery", "username": "arun", "password": "delivery123"})
        del_acc = self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": "#ORD7781"})
        self.assertEqual(del_acc.status_code, 200)
        arun_convs = self.client.get("/api/conversations").get_json()["conversations"]
        arun_channels = {(c["order_id"], c["channel"]) for c in arun_convs}
        self.assertIn(("#ORD7781", "customer_delivery"), arun_channels)
        self.assertIn(("#ORD7781", "delivery_chef"), arun_channels)
        d2c = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "customer_delivery", "message": "On the way to B-402!"},
        )
        self.assertEqual(d2c.status_code, 201)

        # Chef Zoya can now message Assigned Delivery Partner on #ORD7781 (`delivery_chef`)
        self.client.post("/api/auth/login", json={"role": "chef", "username": "zoya", "password": "chef123"})
        c2d = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "delivery_chef", "message": "Package ready at B-305 door."},
        )
        self.assertEqual(c2d.status_code, 201)

        # Another Delivery Partner CANNOT access Arun's assigned order conversation!
        self.client.post(
            "/api/auth/register",
            json={"role": "delivery", "name": "Vikram Rao", "email": "vikram.del@emeraldheights.in", "block": "Block C", "flat_no": "Ground-02", "password": "user123"},
        )
        v_convs = self.client.get("/api/conversations").get_json()["conversations"]
        self.assertFalse(any(c["order_id"] == "#ORD7781" for c in v_convs))
        v_intrude = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": "#ORD7781", "channel": "customer_delivery", "message": "Unauthorized delivery msg"},
        )
        self.assertEqual(v_intrude.status_code, 403)

        # 6. Admin operational monitor is separate from ordinary chat and authorized via /api/admin/conversations
        self.client.post("/api/auth/login", json={"role": "admin", "username": "admin", "password": "Admin@123"})
        adm_personal = self.client.get("/api/chat/messages").get_json()["messages"]
        self.assertFalse(any(m.get("order_id") == "#ORD7781" for m in adm_personal))
        adm_mon = self.client.get("/api/admin/conversations").get_json()
        self.assertTrue(any(c["order_id"] == "#ORD7781" for c in adm_mon["conversations"]))
        self.assertTrue(any(m.get("order_id") == "#ORD7781" and "chilled separately" in m["message"] for m in adm_mon["messages"]))


class SecurityHardeningTestCase(unittest.TestCase):
    """Regression tests for the security & business-logic fixes."""

    def setUp(self) -> None:
        os.environ.pop("GCK_DEMO_PAYMENTS", None)
        self.dbm = reset_db_manager_for_tests()
        self.dbm.seed_legacy_demo_data_for_tests()
        self.app = create_app(db_manager=self.dbm)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def _login(self, role: str, email: str, password: str):
        return self.client.post("/api/auth/login", json={"role": role, "email": email, "password": password})

    def _customer(self):
        return self._login("customer", "ananya@emeraldheights.in", "customer123")

    def _chef_accepts(self, order_id: str, upto: str = "Packing") -> None:
        """Dish 101 is Priya's: she accepts the order and moves it on to `upto` (from Packing a rider may take it)."""
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        res = self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": order_id, "decision": "approve"})
        self.assertEqual(res.status_code, 200, res.get_json())
        for step in ("Food Preparation Started", "Packing", "Food Ready for Delivery"):
            if upto == "Order Accepted by Home Chef":
                break
            res = self.client.post("/api/sync", json={"action": "update_order_status", "orderId": order_id, "status": step})
            self.assertEqual(res.status_code, 200, res.get_json())
            if step == upto:
                break

    def _chef_marks_ready(self, order_id: str) -> str:
        """Priya marks the order ready and reads its pickup OTP (only the chef sees it)."""
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        res = self.client.post("/api/sync", json={"action": "update_order_status", "orderId": order_id, "status": "Food Ready for Delivery"})
        self.assertEqual(res.status_code, 200, res.get_json())
        return next(o for o in self.client.get("/api/orders").get_json()["orders"] if o["id"] == order_id)["pickup_otp"]

    def _wallet(self, email: str = "ananya@emeraldheights.in") -> int:
        return self.dbm.collection("customers").find_one({"email": email})["wallet_balance"]

    def _order(self, qty: int = 1, method: str = "Wallet", **order_fields):
        return self.client.post(
            "/api/sync",
            json={"action": "place_order", "cart": [{"id": 101, "qty": qty}], "order": {"paymentMethod": method, **order_fields}},
        )

    def test_client_total_and_discount_are_ignored(self) -> None:
        self._customer()
        price = self.dbm.collection("food_items").find_one({"id": 101})["price"]
        before = self._wallet()
        res = self._order(qty=2, total=1, discount=999, paymentStatus="Paid via UPI QR")
        self.assertEqual(res.status_code, 201)
        order = res.get_json()["order"]
        self.assertEqual(order["total"], price * 2)
        self.assertEqual(order["discount"], 0)
        self.assertEqual(order["paymentStatus"], "Paid via Wallet")
        self.assertEqual(self._wallet(), before - price * 2)

    def test_coupon_is_validated_by_server(self) -> None:
        self._customer()
        price = self.dbm.collection("food_items").find_one({"id": 101})["price"]
        bad = self._order(qty=2, promoCode="EXPIRED30")
        self.assertEqual(bad.status_code, 400)
        promo = next(p for p in self.client.get("/api/promotions/active").get_json()["promotions"] if p["code"] == "WEEKEND10")
        good = self._order(qty=2, promoCode="WEEKEND10")
        self.assertEqual(good.status_code, 201)
        expected_disc = int(price * 2 * promo["discount"] / 100 + 0.5)  # same rounding as the page (Math.round)
        self.assertEqual(good.get_json()["order"]["total"], price * 2 - expected_disc)

    def test_page_and_scripts_are_never_served_stale(self) -> None:
        # An old cached index.html/backend_sync.js against a newer server broke cart and stock updates.
        self.assertIn("no-cache", self.client.get("/").headers.get("Cache-Control", ""))
        self.assertIn("no-cache", self.client.get("/static/backend_sync.js").headers.get("Cache-Control", ""))
        self.assertEqual(self.client.get("/api/health").headers.get("Cache-Control"), "no-store")

    def test_order_lowers_stock_and_clears_saved_cart(self) -> None:
        self._customer()
        before = next(d for d in self.client.get("/api/bootstrap").get_json()["dishes"] if d["id"] == 101)["availableQty"]
        self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 101, "qty": 3}]})
        self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 101, "qty": 2}]})  # the cart "-" button
        boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual([c["qty"] for c in boot["cart"] if c["id"] == 101], [2])
        res = self._order(qty=2, method="COD")
        self.assertEqual(res.status_code, 201, res.get_json())  # a new order is "201 Created", like every other place_order test
        self.assertEqual(next(d for d in res.get_json()["updatedDishes"] if d["id"] == 101)["availableQty"], before - 2)
        boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(next(d for d in boot["dishes"] if d["id"] == 101)["availableQty"], before - 2)
        self.assertEqual(boot.get("cart") or [], [])

    def test_coupon_rounding_matches_page(self) -> None:
        # 1x Rs65 with 10% off: the page shows Rs58 (Math.round(6.5) = 7), so the server must charge Rs58 too.
        self._customer()
        self.dbm.collection("food_items").update_one({"id": 101}, {"$set": {"price": 65}})
        promo = next(p for p in self.client.get("/api/promotions/active").get_json()["promotions"] if p["code"] == "WEEKEND10")
        self.assertEqual(promo["discount"], 10)
        res = self._order(qty=1, method="COD", promoCode="WEEKEND10")
        self.assertEqual(res.get_json()["order"]["total"], 58)

    def test_wallet_topup_requires_payment_gateway(self) -> None:
        self._customer()
        before = self._wallet()
        res = self.client.patch("/api/customer/profile", json={"wallet_topup": 5000})
        self.assertEqual(res.status_code, 402)
        self.assertEqual(self._wallet(), before)

    def test_customer_subscription_uses_server_price_and_charges_wallet(self) -> None:
        self._customer()
        before = self._wallet()
        res = self.client.post(
            "/api/sync",
            json={"action": "activate_subscription", "plan": {"id": "sub-weekly", "name": "Weekly", "price": 1}},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["activeSubscription"]["price"], 899)
        self.assertEqual(self._wallet(), before - 899)
        fake = self.client.post("/api/sync", json={"action": "activate_subscription", "plan": {"id": "sub-free", "price": 0}})
        self.assertEqual(fake.status_code, 400)

    def test_chef_cannot_modify_other_chefs_dishes_or_orders(self) -> None:
        self._customer()
        placed = self._order(method="COD").get_json()["order"]
        self.client.post("/api/auth/logout")
        self._login("chef", "zoya.chef@emeraldheights.in", "chef123")
        self.assertEqual(self.client.post("/api/sync", json={"action": "update_dish_stock", "dishId": 101, "price": 1}).status_code, 403)
        self.assertEqual(self.client.post("/api/sync", json={"action": "delete_dish", "dishId": 101}).status_code, 403)
        self.assertEqual(
            self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": placed["id"], "decision": "reject"}).status_code,
            403,
        )
        self.client.post("/api/sync", json={"action": "update_chef_availability", "status": "unavailable", "email": "priya.chef@emeraldheights.in"})
        priya = self.dbm.collection("chefs").find_one({"email": "priya.chef@emeraldheights.in"})
        self.assertNotEqual(priya.get("availability_status"), "unavailable")
        self.assertIsNotNone(self.dbm.collection("food_items").find_one({"id": 101}))

    def test_admin_signup_blocked_and_bad_email_rejected(self) -> None:
        res = self.client.post("/api/auth/register", json={
            "role": "admin", "name": "Evil", "email": "evil@x.io", "flat_no": "Z-1", "password": "password123",
        })
        self.assertEqual(res.status_code, 403)
        quote_email = self.client.post("/api/auth/register", json={
            "role": "customer", "name": "Evil", "email": "a'onmouseover=alert(1)@x.io", "flat_no": "Z-1", "password": "password123",
        })
        self.assertEqual(quote_email.status_code, 400)

    def test_random_otp_hidden_from_delivery_and_required(self) -> None:
        self._customer()
        order = self._order(method="COD").get_json()["order"]
        self.assertRegex(order["otp"], r"^\d{4}$")
        self._chef_accepts(order["id"])
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "delivery123")
        boot_orders = self.client.get("/api/bootstrap").get_json()["orders"]
        self.assertTrue(all("otp" not in o for o in boot_orders))
        accepted = self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": order["id"]})
        self.assertEqual(accepted.status_code, 200)
        self.assertNotIn("otp", accepted.get_json()["order"])  # the accept reply must not leak the code either
        pickup_code = self._chef_marks_ready(order["id"])
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "delivery123")
        picked = self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": order["id"], "otp": pickup_code})
        self.assertEqual(picked.status_code, 200, picked.get_json())
        self.assertNotIn(order["otp"], picked.get_data(as_text=True).replace(order["id"], ""))
        for _ in range(5):
            wrong = "0000" if order["otp"] != "0000" else "1111"
            self.client.post("/api/sync", json={"action": "verify_delivery_otp", "orderId": order["id"], "otp": wrong})
        locked = self.client.post("/api/sync", json={"action": "verify_delivery_otp", "orderId": order["id"], "otp": order["otp"]})
        self.assertEqual(locked.status_code, 429)

    def test_delivery_partner_cannot_take_others_delivery(self) -> None:
        self._customer()
        order = self._order(method="COD").get_json()["order"]
        self._chef_accepts(order["id"])
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "delivery123")
        self.assertEqual(self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": order["id"]}).status_code, 200)
        self.client.post("/api/auth/logout")
        self.client.post("/api/auth/register", json={
            "role": "delivery", "name": "Vikram Rao", "email": "vikram.del@emeraldheights.in", "flat_no": "G-02", "password": "user123",
        })
        steal = self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": order["id"]})
        self.assertEqual(steal.status_code, 409)
        charges = self.client.post("/api/sync", json={"action": "delivery_update_charges", "orderId": order["id"], "deliveryCharge": 9999})
        self.assertEqual(charges.status_code, 403)
        self.assertFalse(any(o["id"] == order["id"] for o in self.client.get("/api/orders").get_json()["orders"]))

    def test_cancel_refunds_wallet_and_restores_stock(self) -> None:
        self._customer()
        qty_before = self.dbm.collection("food_items").find_one({"id": 101})["availableQty"]
        wallet_before = self._wallet()
        order = self._order(qty=2).get_json()["order"]
        self.assertEqual(self.dbm.collection("food_items").find_one({"id": 101})["availableQty"], qty_before - 2)
        res = self.client.post(f"/api/orders/{order['id'].replace('#', '%23')}/cancel")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._wallet(), wallet_before)
        self.assertEqual(self.dbm.collection("food_items").find_one({"id": 101})["availableQty"], qty_before)
        again = self.client.post(f"/api/orders/{order['id'].replace('#', '%23')}/cancel")
        self.assertEqual(again.status_code, 400)
        self.assertEqual(self._wallet(), wallet_before)

    def test_duplicate_order_id_gets_new_unique_id(self) -> None:
        self._customer()
        first = self._order(method="COD", id="#GK4242").get_json()["order"]
        second = self._order(method="COD", id="#GK4242").get_json()["order"]
        self.assertEqual(first["id"], "#GK4242")
        self.assertNotEqual(second["id"], "#GK4242")

    def test_notifications_are_private(self) -> None:
        self._customer()
        self._order(method="COD")
        self.dbm.collection("notifications").insert_one({
            "role": "customer", "recipient_email": "ananya@emeraldheights.in", "title": "Private to Ananya", "message": "x", "read": False,
        })
        self.client.post("/api/auth/logout")
        self._login("customer", "rohan@emeraldheights.in", "customer123")
        titles = [n["title"] for n in self.client.get("/api/notifications").get_json()["notifications"]]
        self.assertNotIn("Private to Ananya", titles)

    def test_cross_site_post_is_blocked(self) -> None:
        self._customer()
        res = self.client.post(
            "/api/sync",
            json={"action": "update_cart", "cart": []},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(res.status_code, 403)
        same = self.client.post(
            "/api/sync",
            json={"action": "update_cart", "cart": []},
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(same.status_code, 200)

    def test_disabled_user_loses_session(self) -> None:
        self._login("customer", "rohan@emeraldheights.in", "customer123")
        self.assertEqual(self.client.get("/api/orders").status_code, 200)
        self.dbm.collection("users").update_one({"email": "rohan@emeraldheights.in"}, {"$set": {"active": False}})
        self.assertEqual(self.client.get("/api/orders").status_code, 401)

    def test_html_is_stripped_from_responses(self) -> None:
        self._customer()
        order = self._order(method="COD").get_json()["order"]
        res = self.client.post(
            "/api/sync",
            json={"action": "send_chat_message", "orderId": order["id"], "channel": "customer_chef",
                  "message": '<img src=x onerror="alert(1)">Hi'},
        )
        self.assertEqual(res.status_code, 201)
        msg = res.get_json()["chatMessage"]["message"]
        self.assertNotIn("<", msg)
        self.assertNotIn('"', msg)

    def test_login_rate_limited(self) -> None:
        for _ in range(8):
            self._login("customer", "ananya@emeraldheights.in", "wrong-pass")
        blocked = self._login("customer", "ananya@emeraldheights.in", "customer123")
        self.assertEqual(blocked.status_code, 429)

    def test_flat_mismatch_does_not_leak_flat(self) -> None:
        res = self.client.post("/api/auth/login", json={
            "role": "customer", "email": "ananya@emeraldheights.in", "flat_no": "Z-999", "password": "customer123",
        })
        self.assertEqual(res.status_code, 401)
        self.assertNotIn("B-402", res.get_json()["error"])

    def test_malformed_and_unknown_actions_return_400(self) -> None:
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        self.assertEqual(self.client.post("/api/sync", json={"action": "no_such_action"}).status_code, 400)
        self.assertEqual(self.client.post("/api/sync", json={"action": "log_waste", "preparedQty": {"x": 1}}).status_code, 201)
        self.assertIn(self.client.post("/api/sync", json={"action": "delete_dish"}).status_code, (400, 404))

    def test_health_hides_connection_details_from_public(self) -> None:
        data = self.client.get("/api/health").get_json()
        self.assertIsNone(data["database_url"])
        self.assertIsNone(data["database_error"])

    def test_upload_rejects_non_image_bytes(self) -> None:
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        res = self.client.post(
            "/api/chef/upload-food-image",
            data={"name": "Fake", "image": (io.BytesIO(b"<html>not an image</html>"), "fake.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 400)

    # ------------------------------------------------------------------ fixes from the end-to-end browser review
    def _page(self) -> str:
        return self.client.get("/").get_data(as_text=True)

    def _sync_js(self) -> str:
        res = self.client.get("/static/backend_sync.js")
        try:
            return res.get_data(as_text=True)
        finally:
            res.close()

    def test_calendar_is_fetched_only_for_the_signed_in_role(self) -> None:
        # renderAll() drew the delivery calendar for every role and fetched scope=delivery: 401 for visitors,
        # 403 for customers on every page load. The page must only fetch scopes the session may see ...
        js = self._sync_js()
        self.assertIn('if (sessionRole !== "admin" && sessionRole !== prefix)', js)
        self.assertIn("sessionRole = role", js)
        # ... and the server gives a non-admin its own report whatever scope is asked for.
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        own = self.client.get("/api/reports/calendar?month=2026-01&scope=chef").get_json()
        asked_delivery = self.client.get("/api/reports/calendar?month=2026-01&scope=delivery").get_json()
        self.assertEqual(asked_delivery, own)

    def test_delivery_cannot_take_order_before_chef_accepts(self) -> None:
        self._customer()
        order = self._order(method="COD").get_json()["order"]
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "delivery123")
        self.assertEqual(self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": order["id"]}).status_code, 409)
        self.assertEqual(self.client.post("/api/sync", json={"action": "delivery_pickup_order", "orderId": order["id"]}).status_code, 409)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": order["id"]})["status"], "Order Placed")

    def test_reaccepting_picked_up_order_does_not_move_it_back(self) -> None:
        self._customer()
        order = self._order(method="COD").get_json()["order"]
        self._chef_accepts(order["id"])
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "delivery123")
        self.assertEqual(self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": order["id"]}).status_code, 200)
        code = self._chef_marks_ready(order["id"])
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "delivery123")
        self.assertEqual(self.client.post("/api/sync", json={"action": "delivery_pickup_order", "orderId": order["id"], "etaTime": "7:45 PM", "pickupOtp": code}).status_code, 200)
        again = self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": order["id"]})
        self.assertEqual(again.status_code, 409)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": order["id"]})["status"], "Handed to Delivery Partner")

    def test_bulk_order_success_does_not_throw(self) -> None:
        # The page called new bootstrap.Tab(#tab-cust-orders), an element that does not exist, so a saved bulk
        # order showed an error toast.
        js = self._sync_js()
        self.assertNotIn('getElementById("tab-cust-orders")', js)
        self.assertNotIn('id="tab-cust-orders"', self._page())
        start = js.index('const bulkForm = document.getElementById("bulkOrderForm")')
        self.assertIn('navigateCustomerPage("orders")', js[start:js.index("bulkForm.addEventListener", start) + 2500])

    def test_profile_form_can_be_saved_and_keeps_phone(self) -> None:
        page = self._page()
        # type="url" rejected the relative avatar path the page fills in, so the form never submitted.
        self.assertNotIn('type="url" id="profAvatarUrlInput"', page)
        self.assertIn('id="profAvatarUrlInput"', page)
        js = self._sync_js()
        self.assertIn('phone: optional("profPhoneInput")', js)
        # The server keeps the saved phone when the page does not send one.
        self._customer()
        self.client.patch("/api/customer/profile", json={"phone": "+91 90000 11111"})
        res = self.client.patch("/api/customer/profile", json={"name": "Ananya Sharma", "diet_preference": "Veg"})
        self.assertEqual(res.status_code, 200, res.get_json())
        cust = self.dbm.collection("customers").find_one({"email": "ananya@emeraldheights.in"})
        self.assertEqual(cust["phone"], "+91 90000 11111")
        self.assertEqual(cust["flat_no"], "B-402")

    def test_chef_queue_uses_server_statuses(self) -> None:
        full = self._page()
        page = full[full.index('const chefOrdersEl = document.getElementById("chefOrdersList")'):full.index("function cancelCustomerOrder(")]
        # "Delivered Successfully" / "Picked Up by Delivery Partner" are never set by the server, so delivered and
        # picked-up orders were missing from the chef's filters and still showed Start Prep / Mark Ready.
        self.assertNotIn('o.status === "Delivered Successfully"', page)
        self.assertNotIn('o.status === "Picked Up by Delivery Partner"', page)
        self.assertIn('const chefDeliveredStatuses = ["Delivered", "Order Delivered"];', page)
        self.assertIn('const canStartPrep = o.status === "Order Accepted by Home Chef";', page)

    def test_status_changes_wait_for_server(self) -> None:
        # The page used to show a new status even when the server refused it.
        js = self._sync_js()
        start = js.index("window.updateOrderStatus = async function")
        body = js[start:js.index("};", start)]
        self.assertLess(body.index("apiJson("), body.index("origUpdateOrderStatus("))
        start = js.index("window.chefDecisionOrder = async function")
        body = js[start:js.index("};", start)]
        self.assertLess(body.index("apiJson("), body.index("origChefDecisionOrder("))

    def test_cart_never_exceeds_stock(self) -> None:
        page = self._page()
        self.assertIn("if (!d.acceptPreorder && effQty > 0 && nextQty > effQty)", page)
        # Every "+" (cards and dish page share one stepper) stops at stock.
        self.assertIn('${busy || atMax ? "disabled" : ""}', page)

    def test_chef_sales_page_periods_calendar_and_day(self) -> None:
        orders = self.dbm.collection("orders")
        orders.delete_many({})
        now = datetime.now(INDIA_TZ)
        day = lambda n: (now - timedelta(days=n)).strftime("%Y-%m-%d")
        priya, kitchen = "priya.chef@emeraldheights.in", "Priya's Home Kitchen"
        for n, (back, total, status, who, mail) in enumerate((
            (0, 100, "Order Placed", kitchen, priya), (0, 900, "Cancelled", kitchen, priya),
            (1, 200, "Order Delivered", kitchen, priya), (2, 300, "Order Delivered", kitchen, priya),
            (6, 400, "Order Delivered", kitchen, priya), (7, 50, "Order Delivered", kitchen, priya),
            (1, 777, "Order Delivered", "Antony's Kitchen", "antony.chef@emeraldheights.in"),
        )):
            orders.insert_one({"id": f"#S{n}", "chefName": who, "chef_email": mail, "total": total, "status": status, "order_date": day(back),
                               "otp": "1234", "pickup_otp": "5678", "items": [{"name": "Idly", "qty": 1, "price": total, "chef": who, "chef_email": mail}]})
        self.assertEqual(self.client.get("/api/chef/sales").status_code, 401)
        self._customer()
        self.assertEqual(self.client.get("/api/chef/sales").status_code, 403)
        self._login("chef", priya, "chef123")
        res = self.client.get("/api/chef/sales").get_json()
        got = {p["key"]: (p["total_sales"], p["orders_count"]) for p in res["periods"]}
        self.assertEqual((got["today"], got["yesterday"], got["day_before"], got["week"]), ((100, 1), (200, 1), (300, 1), (1000, 4)))
        self.assertEqual(got["month"][0] + got["last_month"][0], 1050)
        # One chosen day: Antony's order is not there, and no OTP is sent.
        res = self.client.get(f"/api/chef/sales?from={day(1)}&to={day(1)}&month={day(1)[:7]}").get_json()
        self.assertEqual((res["selected"]["total_sales"], res["selected"]["chef_net_earnings"]), (200, 180))
        self.assertEqual([o["id"] for o in res["selected"]["orders"]], ["#S2"])
        self.assertEqual(res["selected"]["dishes"], [{"dish_name": "Idly", "qty": 1, "revenue": 200}])
        self.assertEqual({d["date"]: d["total_sales"] for d in res["days"]}[day(1)], 200)
        self.assertNotIn("5678", str(res))
        # A cancelled order is listed but never counted.
        res = self.client.get("/api/chef/sales").get_json()["selected"]
        self.assertEqual((len(res["orders"]), res["total_sales"]), (2, 100))
        for bad in ("from=2026-13-45", "from=abc&to=1", "month=2026-99", "month=9999999"):
            self.assertEqual(self.client.get(f"/api/chef/sales?{bad}").status_code, 200, bad)

    def _sales_order(self, oid: str, when: datetime, total: int, status: str = "Order Delivered", **more: Any) -> None:
        priya, kitchen = "priya.chef@emeraldheights.in", "Priya's Home Kitchen"
        self.dbm.collection("orders").insert_one({
            "id": oid, "chefName": kitchen, "chef_email": priya, "total": total, "status": status, "customerName": "Ravi",
            "order_date": when.strftime("%Y-%m-%d"), "created_at": when.astimezone(timezone.utc).isoformat(), "itemsSummary": "1x Idly",
            "items": [{"name": "Idly", "qty": 1, "price": total, "chef": kitchen, "chef_email": priya}], **more})

    def test_chef_sales_split_and_fair_comparison(self) -> None:
        self.dbm.collection("orders").delete_many({})
        noon = datetime(2026, 12, 15, 12, 0, tzinfo=INDIA_TZ)
        self._sales_order("#T1", noon - timedelta(hours=1), 200)
        self._sales_order("#T2", noon - timedelta(minutes=30), 100, "Packing")
        self._sales_order("#T3", noon - timedelta(minutes=20), 500, "Cancelled")
        self._sales_order("#Y1", noon - timedelta(days=1, hours=2), 100)
        self._sales_order("#Y2", noon - timedelta(days=1) + timedelta(hours=6), 900)  # yesterday evening
        self._sales_order("#N1", datetime(2026, 11, 10, 9, 0, tzinfo=INDIA_TZ), 400)
        self._sales_order("#N2", datetime(2026, 11, 28, 9, 0, tzinfo=INDIA_TZ), 800)
        args = (self.dbm, "Priya's Home Kitchen", "priya.chef@emeraldheights.in")
        with patch("app._india_now", return_value=noon):
            sel = _compute_chef_sales(*args)["selected"]
            self.assertEqual((sel["delivered"]["total_sales"], sel["in_progress"]["total_sales"], sel["not_counted"], sel["average_order"]), (200, 100, 1, 150))
            # Noon today is compared with yesterday until noon, not with the whole of yesterday.
            self.assertEqual(sel["previous"]["chef_net_earnings"], 90)
            self.assertEqual((len(sel["trend"]), sel["trend"][-1]["earned"], sel["trend"][-1]["in_progress"]), (7, 180, 90))
            self.assertIsNone(sel["busiest_hour"])
            month = _compute_chef_sales(*args, "", "2026-12-01", "2026-12-15")["selected"]
            self.assertEqual((month["previous"]["from"], month["previous"]["to"], month["previous"]["chef_net_earnings"]), ("2026-11-01", "2026-11-15", 360))
            last = _compute_chef_sales(*args, "", "2026-11-01", "2026-11-30")["selected"]
            self.assertEqual((last["previous"]["from"], last["previous"]["to"], len(last["trend"])), ("2026-10-01", "2026-10-31", 30))

    def test_chef_sales_report_file(self) -> None:
        self.dbm.collection("orders").delete_many({})
        now = datetime.now(INDIA_TZ)
        self._sales_order("#R1", now, 200, customerName="=HYPERLINK(1)")
        self._sales_order("#R2", now, 100, "Cancelled")
        self._sales_order("#A1", now, 777, chefName="Antony's Kitchen", chef_email="antony.chef@emeraldheights.in",
                          items=[{"name": "Parotta", "qty": 1, "price": 777, "chef": "Antony's Kitchen", "chef_email": "antony.chef@emeraldheights.in"}])
        self.assertEqual(self.client.get("/api/chef/sales.csv").status_code, 401)
        self._customer()
        self.assertEqual(self.client.get("/api/chef/sales.csv").status_code, 403)
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        text = self.client.get("/api/chef/sales.csv").get_data(as_text=True)
        self.assertIn("#R1", text)
        self.assertNotIn("#A1", text)
        self.assertIn("'=HYPERLINK", text)
        self.assertTrue(text.strip().endswith("200,20,180"), text)

    def test_sales_days_follow_indian_time(self) -> None:
        # 1:30 AM on 1 January in India is still 31 December in UTC.
        late = "2026-12-31T20:00:00+00:00"
        self.assertEqual(_doc_date_str({"order_date": "2026-12-31", "created_at": late}, ""), "2027-01-01")
        self.assertEqual(_doc_date_str({"order_date": "2027-01-01", "created_at": late}, ""), "2027-01-01")
        self.assertEqual(_doc_date_str({"order_date": "2026-12-31", "created_at": "2026-12-31T10:00:00+00:00"}, ""), "2026-12-31")
        self.assertEqual(_doc_date_str({"order_date": "2026-12-20"}, ""), "2026-12-20")

    def test_stars_alone_are_a_valid_review(self) -> None:
        self._customer()
        oid = self._order(method="COD").get_json()["order"]["id"]
        res = self.client.post("/api/sync", json={"action": "submit_review", "orderId": oid, "rating": 4, "foodQualityRating": 4})
        self.assertEqual(res.status_code, 201, res.get_json())
        self.assertEqual(res.get_json()["review"]["food_rating"], 4)
        self.assertIsNone(res.get_json()["review"]["delivery_rating"])
        # No star is chosen for the customer, and a redraw keeps what they chose.
        page = self._page()
        self.assertIn('<option value="">Food</option>', page)
        self.assertIn("keepFieldValues(custOrdersEl", page)

    def test_chat_is_received_without_a_reload(self) -> None:
        js = self._sync_js()
        self.assertIn('apiJson("/api/chat/messages"', js)
        self.assertIn("setInterval(() => {\n    chatTick += 1;", js.replace("\r\n", "\n"))
        self._customer()
        self.client.post("/api/sync", json={
            "action": "send_chat_message", "orderId": "GENERAL", "channel": "customer_chef",
            "chefEmail": "antony.chef@emeraldheights.in", "message": "Less spicy please",
        })
        for email, seen in (("antony.chef@emeraldheights.in", True), ("priya.chef@emeraldheights.in", False)):
            self.client.post("/api/auth/logout")
            self._login("chef", email, "chef123")
            msgs = self.client.get("/api/chat/messages").get_json()["messages"]
            self.assertEqual(any(m["message"] == "Less spicy please" for m in msgs), seen, email)

    def test_opening_the_site_reads_each_list_once(self) -> None:
        # 40 to 100 database questions per login, more with every order, made signing in slow on the live site.
        self._customer()
        for _ in range(3):
            self.assertEqual(self._order(method="COD").status_code, 201)
        self.client.get("/api/bootstrap")
        real, asked = self.dbm.collection, []

        class Counting:
            def __init__(self, name):
                self._name, self._col = name, real(name)

            def __getattr__(self, attr):
                asked.append((self._name, attr))
                return getattr(self._col, attr)

        for role, email, password in (("customer", "ananya@emeraldheights.in", "customer123"), ("chef", "priya.chef@emeraldheights.in", "chef123"), ("admin", "admin@emeraldheights.in", "Admin@123")):
            self._login(role, email, password)
            asked.clear()
            with patch.object(self.dbm, "collection", side_effect=Counting):
                self.assertEqual(self.client.get("/api/bootstrap").status_code, 200)
            self.assertLessEqual(len(asked), 40, (role, asked))
            self.assertLessEqual(asked.count(("orders", "find")), 3, role)

    def test_request_reads_sees_its_own_changes(self) -> None:
        once = RequestReads(self.dbm)
        users = once.collection("users")
        before = users.find_one({"email": "ananya@emeraldheights.in"})
        list(users.find({}))
        users.update_one({"email": before["email"]}, {"$set": {"phone": "12345"}})
        self.assertEqual(users.find_one({"email": before["email"]})["phone"], "12345")
        self.assertEqual([u["phone"] for u in users.find({}) if u["email"] == before["email"]], ["12345"])
        top = sorted((d["id"] for d in self.dbm.collection("food_items").find({})), reverse=True)[:2]
        self.assertEqual([d["id"] for d in once.collection("food_items").find({}).sort("id", -1).limit(2)], top)
        self.assertIsNone(users.find_one({"email": "nobody@x.in"}))

    def test_rider_page_keeps_updating_and_shows_new_pickups_first(self) -> None:
        js, page = self._sync_js(), self._page()
        self.assertNotIn("if (typing) return;", js)  # an open chat stopped every update
        self.assertIn("keepTyping(() => {", js)
        self.assertIn("New pickup: ${o.id}", js)
        self.assertIn("const rank = o => isPending(o) ? 0 : isAccepted(o) ? 1 : isPickedUp(o) ? 2 : 3;", page)

    def test_chat_box_opens_on_the_person_who_wrote(self) -> None:
        # A chef's box opened on the first customer of the list, and a customer's always on Priya's kitchen.
        page = self._page()
        self.assertIn("if (waiting.length && !typing && !waiting.some(t => t.key === openFloatingThreadKey())) showChatThreadOf(waiting[0].last);", page)
        self.assertIn('id="floatingChatOther"', page)
        self.assertIn('<option value="">Choose a kitchen</option>', page)
        self.assertIn("prevChef ? prevChef : likelyChefEmail()", page)
        self.assertIn("const unreadCount = unreadChats().reduce(", page)
        self.assertIn("Choose which kitchen you want to message first.", self._sync_js())

    def test_order_chat_goes_to_the_kitchen_of_the_order(self) -> None:
        self._customer()
        oid = self._order(method="COD").get_json()["order"]["id"]  # dish 101 is Priya's
        res = self.client.post("/api/sync", json={
            "action": "send_chat_message", "orderId": oid, "channel": "customer_chef",
            "chefEmail": "antony.chef@emeraldheights.in", "message": "Is it ready?",
        })
        self.assertEqual(res.get_json()["chatMessage"]["chef_email"], "priya.chef@emeraldheights.in")
        # Nobody would receive this one, so the customer is told instead.
        res = self.client.post("/api/sync", json={"action": "send_chat_message", "orderId": oid, "channel": "customer_delivery", "message": "Where are you?"})
        self.assertEqual(res.status_code, 409)

    def test_review_form_only_after_delivery(self) -> None:
        self.assertIn('${!(o.status === "Order Delivered" || o.status === "Delivered") ? "" : o.reviewed', self._page())

    def test_add_dish_skips_ai_image_without_key(self) -> None:
        keys = {k: "" for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY", "HF_TOKEN", "HUGGINGFACE_API_KEY")}
        with patch.dict(os.environ, keys, clear=False):
            self._login("chef", "priya.chef@emeraldheights.in", "chef123")
            self.assertIs(self.client.get("/api/bootstrap").get_json()["imageGenerationAvailable"], False)
        with patch.dict(os.environ, {**keys, "HF_TOKEN": "x"}, clear=False):
            self.assertIs(self.client.get("/api/bootstrap").get_json()["imageGenerationAvailable"], True)
        self.client.post("/api/auth/logout")
        self.assertIs(self.client.get("/api/bootstrap").get_json()["imageGenerationAvailable"], False)
        self.assertIn("window.__gckImageGenAvailable !== false", self._sync_js())

    def test_every_half_step_utility_class_is_defined(self) -> None:
        # gap-1.5, px-2.5, p-2.5, min-w-0 ... are not Bootstrap classes; undefined, they did nothing (buttons touching,
        # text against borders, chat headers pushed off small screens).
        import re as _re
        page = self._page()
        css = page[: page.index("</style>")]
        used = set(_re.findall(r'class="[^"]*?\b((?:gap|[mp][trblxy]?)-\d\.5|min-w-0)\b', page))
        used |= set(_re.findall(r'\b((?:gap|[mp][trblxy]?)-\d\.5)\b', self._sync_js()))
        self.assertTrue(used)
        for cls in used:
            self.assertIn("." + cls.replace(".", "\\.") + " {", css, cls)

    def test_mobile_layout_rules(self) -> None:
        page = self._page()
        self.assertIn(".admin-shell { flex-direction: column; align-items: stretch; }", page)  # panels ran off phones
        self.assertIn(".nc-card-actions .btn { white-space: nowrap; }", page)  # "Add to Cart" broke onto 3 lines
        self.assertEqual(page.count('class="nc-card-actions'), 2)
        self.assertIn(".gck-navbar.sticky-top { position: static; }", page)  # 460px sticky header on phones

    # ------------------------------------------------------------------ 8-stage chef workflow + pickup OTP
    def _as(self, who: str) -> None:
        self.client.post("/api/auth/logout")
        creds = {
            "customer": ("customer", "ananya@emeraldheights.in", "customer123"),
            "chef": ("chef", "priya.chef@emeraldheights.in", "chef123"),
            "zoya": ("chef", "zoya.chef@emeraldheights.in", "chef123"),
            "delivery": ("delivery", "arun.delivery@emeraldheights.in", "delivery123"),
            "admin": ("admin", "admin@emeraldheights.in", "Admin@123"),
        }[who]
        res = self._login(*creds)
        self.assertEqual(res.status_code, 200, res.get_json())

    def _status(self, order_id: str, status: str):
        return self.client.post("/api/sync", json={"action": "update_order_status", "orderId": order_id, "status": status})

    def _titles(self) -> list:
        return [n.get("title", "") for n in self.client.get("/api/notifications").get_json()["notifications"]]

    def _new_order(self) -> dict:
        self._as("customer")
        res = self._order(qty=1, method="COD")
        self.assertEqual(res.status_code, 201, res.get_json())
        return res.get_json()["order"]

    def test_full_order_flow_through_all_stages_with_notifications(self) -> None:
        order = self._new_order()
        oid = order["id"]
        self._as("chef")
        self.assertTrue(any(t.startswith(f"New order {oid}: 1x ") for t in self._titles()))
        self.assertEqual(self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": "approve"}).status_code, 200)
        for step in ("Food Preparation Started", "Packing"):
            self.assertEqual(self._status(oid, step).status_code, 200)
        self._as("delivery")
        self.assertTrue(any(t.startswith(f"New pickup available: {oid} (") for t in self._titles()))
        self.assertEqual(self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": oid}).status_code, 200)
        self._as("chef")
        self.assertIn(f"Arun accepted delivery of {oid}", self._titles())
        self.assertEqual(self._status(oid, "Food Ready for Delivery").status_code, 200)
        code = next(o for o in self.client.get("/api/orders").get_json()["orders"] if o["id"] == oid)["pickup_otp"]
        self._as("delivery")
        self.assertTrue(any(t.startswith(f"Order {oid} is packed and ready at ") for t in self._titles()))
        self.assertEqual(self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": oid, "otp": code}).status_code, 200)
        self.assertEqual(self._status(oid, "Out for Delivery").status_code, 200)
        done = self.client.post("/api/sync", json={"action": "verify_delivery_otp", "orderId": oid, "otp": order["otp"]})
        self.assertEqual(done.status_code, 200, done.get_json())
        self._as("chef")
        self.assertIn(f"Pickup confirmed for {oid}", self._titles())
        # The customer got one message per step, in order.
        self._as("customer")
        titles = self._titles()
        for expected in (
            f"Your order {oid} was accepted by Priya's Home Kitchen",
            f"Your order {oid} is being prepared",
            f"Your order {oid} is being packed",
            f"Your order {oid} is ready for pickup",
            f"Your order {oid} was handed to Arun for delivery",
            f"Your order {oid} is out for delivery",
            f"Your order {oid} was delivered",
        ):
            self.assertIn(expected, titles)
        # ... and nobody else's: chefs' and riders' messages stay with them.
        self.assertFalse(any(t.startswith(("New order", "New pickup", "Pickup confirmed")) for t in titles))
        doc = self.dbm.collection("orders").find_one({"id": oid})
        self.assertEqual(doc["status"], "Order Delivered")
        for stage in ("Order Placed", "Order Accepted by Home Chef", "Food Preparation Started", "Packing",
                      "Food Ready for Delivery", "Handed to Delivery Partner", "Out for Delivery", "Order Delivered"):
            self.assertIn(stage, doc["stage_times"])
        # No notification ever carries a code.
        for n in self.dbm.collection("notifications").find({"order_id": oid}):
            text = n["title"] + " " + n["message"]
            self.assertNotIn(order["otp"], text.replace(oid, ""))
            self.assertNotIn(code, text.replace(oid, ""))

    def test_chef_cannot_skip_or_go_back(self) -> None:
        oid = self._new_order()["id"]
        self._as("chef")
        self.assertEqual(self._status(oid, "Food Preparation Started").status_code, 400)  # not accepted yet
        self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": "approve"})
        self.assertEqual(self._status(oid, "Food Ready for Delivery").status_code, 400)  # Accepted -> Ready skips 2 steps
        self.assertEqual(self._status(oid, "Food Preparation Started").status_code, 200)
        self.assertEqual(self._status(oid, "Order Accepted by Home Chef").status_code, 400)  # back
        self.assertEqual(self.dbm.collection("orders").find_one({"id": oid})["status"], "Food Preparation Started")

    def test_hand_over_needs_a_rider(self) -> None:
        oid = self._new_order()["id"]
        self._chef_accepts(oid, upto="Food Ready for Delivery")
        res = self._status(oid, "Handed to Delivery Partner")
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.get_json()["error"], "No delivery partner has accepted this order yet")

    def test_other_chef_cannot_change_order(self) -> None:
        oid = self._new_order()["id"]
        self._as("zoya")
        self.assertEqual(self._status(oid, "Order Accepted by Home Chef").status_code, 403)
        self.assertEqual(self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": "approve"}).status_code, 403)

    def test_each_role_sees_only_its_own_code(self) -> None:
        self._as("customer")
        placed = self._order(qty=1, method="COD").get_json()["order"]
        oid = placed["id"]
        self.assertIn("otp", placed)
        self.assertNotIn("pickup_otp", placed)
        for o in self.client.get("/api/bootstrap").get_json()["orders"] + self.client.get("/api/orders").get_json()["orders"]:
            self.assertNotIn("pickup_otp", o)
        doc = self.dbm.collection("orders").find_one({"id": oid})
        self.assertRegex(doc["pickup_otp"], r"^\d{4}$")
        self.assertNotEqual(doc["pickup_otp"], doc["otp"])
        self._as("chef")
        for body in (self.client.get("/api/bootstrap").get_json(), self.client.get("/api/orders").get_json()):
            mine = next(o for o in body["orders"] if o["id"] == oid)
            self.assertEqual(mine["pickup_otp"], doc["pickup_otp"])
            self.assertNotIn("otp", mine)
        self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": "approve"})
        for step in ("Food Preparation Started", "Packing", "Food Ready for Delivery"):
            self.assertNotIn(doc["otp"], self._status(oid, step).get_data(as_text=True).replace(oid, ""))
        self._as("delivery")
        raw = [
            self.client.get("/api/bootstrap").get_data(as_text=True),
            self.client.get("/api/orders").get_data(as_text=True),
            self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": oid}).get_data(as_text=True),
            self.client.post("/api/sync", json={"action": "delivery_pickup_order", "orderId": oid, "etaTime": "8:00 PM"}).get_data(as_text=True),
            self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": oid, "otp": doc["pickup_otp"]}).get_data(as_text=True),
            self.client.post("/api/sync", json={"action": "delivery_mark_delivered", "orderId": oid, "otp": doc["otp"]}).get_data(as_text=True),
        ]
        for text in raw:
            self.assertNotIn('"otp"', text)
            self.assertNotIn('"pickup_otp"', text)
        self._as("admin")
        mine = next(o for o in self.client.get("/api/orders").get_json()["orders"] if o["id"] == oid)
        self.assertIn("otp", mine)
        self.assertIn("pickup_otp", mine)

    def test_pickup_otp_wrong_code_and_lockout(self) -> None:
        oid = self._new_order()["id"]
        self._chef_accepts(oid)
        self._as("delivery")
        self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": oid})
        code = self._chef_marks_ready(oid)
        self._as("delivery")
        wrong = "0000" if code != "0000" else "1111"
        bad = self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": oid, "otp": wrong})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.get_json()["error"], "Invalid pickup OTP. Please check with the chef.")
        for _ in range(4):
            self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": oid, "otp": wrong})
        locked = self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": oid, "otp": code})
        self.assertEqual(locked.status_code, 429)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": oid})["status"], "Food Ready for Delivery")

    def test_delivery_needs_pickup_first_and_only_assigned_rider_confirms(self) -> None:
        order = self._new_order()
        oid = order["id"]
        self._chef_accepts(oid)
        self._as("delivery")
        self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": oid})
        # The old direct pickup no longer moves the order.
        self.client.post("/api/sync", json={"action": "delivery_pickup_order", "orderId": oid, "etaTime": "7:45 PM"})
        self.assertEqual(self.dbm.collection("orders").find_one({"id": oid})["status"], "Packing")
        early = self.client.post("/api/sync", json={"action": "verify_delivery_otp", "orderId": oid, "otp": order["otp"]})
        self.assertEqual(early.status_code, 409)
        self.assertEqual(early.get_json()["error"], "Confirm pickup with the chef's OTP first.")
        self.assertEqual(self.client.post("/api/sync", json={"action": "delivery_mark_delivered", "orderId": oid, "otp": order["otp"]}).status_code, 409)
        self.assertEqual(self._status(oid, "Out for Delivery").status_code, 409)
        code = self._chef_marks_ready(oid)
        # Another rider cannot confirm pickup.
        self.client.post("/api/auth/logout")
        self.client.post("/api/auth/register", json={
            "role": "delivery", "name": "Vikram Rao", "email": "vikram.pickup@emeraldheights.in", "flat_no": "G-03",
            "password": "user1234", "confirm_password": "user1234",
        })
        self.client.post("/api/auth/logout")
        self._login("delivery", "vikram.pickup@emeraldheights.in", "user1234")
        self.assertEqual(self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": oid, "otp": code}).status_code, 403)
        # Arun confirms with the chef's code, then delivers with the customer's code.
        self._as("delivery")
        ok = self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": oid, "otp": code})
        self.assertEqual(ok.status_code, 200)
        doc = self.dbm.collection("orders").find_one({"id": oid})
        self.assertTrue(doc["pickup_otp_verified"])
        self.assertTrue(doc["picked_up_at"])
        self.assertEqual(doc["status"], "Handed to Delivery Partner")
        delivered = self.client.post("/api/sync", json={"action": "delivery_mark_delivered", "orderId": oid, "otp": order["otp"]})
        self.assertEqual(delivered.status_code, 200)
        self._as("customer")
        self.assertIn(f"Your order {oid} was handed to Arun for delivery", self._titles())
        msgs = [n["message"] for n in self.client.get("/api/notifications").get_json()["notifications"]]
        self.assertIn(f"Arun has collected your order {oid} from Priya's Home Kitchen.", msgs)

    # ------------------------------------------------------------------ WhatsApp
    CUST_WA = "9876500001"
    CHEF_WA = "9123400002"

    def _enable_whatsapp(self, customer: bool = True, chef: bool = True) -> None:
        self._as("customer")
        res = self.client.patch("/api/customer/profile", json={"whatsapp_number": self.CUST_WA, "whatsapp_enabled": customer})
        self.assertEqual(res.status_code, 200, res.get_json())
        self._as("chef")
        res = self.client.post("/api/chef/profile", json={"whatsapp_number": f"+91 {self.CHEF_WA}", "whatsapp_enabled": chef})
        self.assertEqual(res.status_code, 200, res.get_json())

    def _wa(self, order_id: str):
        from urllib.parse import quote as _q
        return self.client.get(f"/api/orders/{_q(order_id, safe='')}/whatsapp")

    def test_whatsapp_number_validation(self) -> None:
        self._as("customer")
        for bad in ("12345", "5876543210", "98765432101"):
            self.assertEqual(self.client.patch("/api/customer/profile", json={"whatsapp_number": bad}).status_code, 400, bad)
        self.assertEqual(self.client.patch("/api/customer/profile", json={"whatsapp_number": "", "whatsapp_enabled": True}).status_code, 400)
        ok = self.client.patch("/api/customer/profile", json={"whatsapp_number": "+91 98765-00001", "whatsapp_enabled": True})
        self.assertEqual(ok.status_code, 200)
        cust = self.dbm.collection("customers").find_one({"email": "ananya@emeraldheights.in"})
        self.assertEqual((cust["whatsapp_number"], cust["whatsapp_enabled"]), ("+919876500001", True))
        self._as("chef")
        self.assertEqual(self.client.post("/api/chef/profile", json={"whatsapp_number": "0000"}).status_code, 400)

    def test_whatsapp_link_only_for_the_order_pair(self) -> None:
        from urllib.parse import unquote
        order = self._new_order()
        oid = order["id"]
        self._enable_whatsapp()
        self._as("customer")
        res = self._wa(oid)
        self.assertEqual(res.status_code, 200, res.get_json())
        link = res.get_json()["link"]
        self.assertTrue(link.startswith(f"https://wa.me/91{self.CHEF_WA}?text="))
        text = unquote(link.split("?text=", 1)[1])
        self.assertEqual(text, f"Hi Priya's Home Kitchen, this is Ananya (B-402) about order {oid} ({order['itemsSummary']}).")
        self.assertNotIn(order["otp"], text.replace(oid, ""))
        doc = self.dbm.collection("orders").find_one({"id": oid})
        self.assertNotIn(doc["pickup_otp"], text.replace(oid, ""))
        # The chef gets a link to the customer.
        self._as("chef")
        link = self._wa(oid).get_json()["link"]
        self.assertTrue(link.startswith(f"https://wa.me/91{self.CUST_WA}?text="))
        self.assertEqual(unquote(link.split("?text=", 1)[1]), f"Hi Ananya, Priya's Home Kitchen here about your order {oid}.")
        # Nobody else: another chef, the delivery partner, another customer.
        self._as("zoya")
        self.assertEqual(self._wa(oid).status_code, 403)
        self._as("delivery")
        self.assertEqual(self._wa(oid).status_code, 403)
        self.client.post("/api/auth/logout")
        self.client.post("/api/auth/register", json={
            "role": "customer", "name": "Kavya Menon", "email": "kavya.wa@emeraldheights.in", "block": "Block C",
            "flat_no": "C-306", "password": "password123", "confirm_password": "password123",
        })
        self.client.post("/api/auth/logout")
        self._login("customer", "kavya.wa@emeraldheights.in", "password123")
        self.assertEqual(self._wa(oid).status_code, 403)
        # Numbers never reach the page through bootstrap.
        body = self.client.get("/api/bootstrap").get_data(as_text=True)
        self.assertNotIn(self.CHEF_WA, body)
        self.assertNotIn(self.CUST_WA, body)

    def test_whatsapp_refused_when_disabled_or_closed(self) -> None:
        oid = self._new_order()["id"]
        self._enable_whatsapp(customer=True, chef=False)
        self._as("customer")
        res = self._wa(oid)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.get_json()["error"], "Chef hasn't enabled WhatsApp")
        self._enable_whatsapp(customer=False, chef=True)
        self._as("chef")
        self.assertEqual(self._wa(oid).status_code, 403)
        self._as("customer")
        self.assertEqual(self._wa(oid).status_code, 403)
        # Delivered more than 24 hours ago, or cancelled: closed.
        self._enable_whatsapp()
        old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        self.dbm.collection("orders").update_one({"id": oid}, {"$set": {"status": "Delivered", "delivered_at": old}})
        self._as("customer")
        self.assertEqual(self._wa(oid).status_code, 403)
        self.dbm.collection("orders").update_one({"id": oid}, {"$set": {"status": "Cancelled"}})
        self.assertEqual(self._wa(oid).status_code, 403)

    def test_whatsapp_auto_messages_off_by_default(self) -> None:
        oid = self._new_order()["id"]
        self._enable_whatsapp()
        self._as("chef")
        with patch.dict(os.environ, {"WHATSAPP_ENABLED": "0", "WHATSAPP_TOKEN": "t", "WHATSAPP_PHONE_NUMBER_ID": "123",
                                     "WHATSAPP_TEMPLATE_ORDER_UPDATE": "order_update"}), \
                patch("app._run_in_background", side_effect=lambda fn, *a: fn(*a)), patch("requests.post") as post:
            self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": "approve"})
            post.assert_not_called()

    def test_whatsapp_auto_messages_when_enabled(self) -> None:
        order = self._new_order()
        oid = order["id"]
        self._enable_whatsapp()
        self._as("chef")
        env = {"WHATSAPP_ENABLED": "1", "WHATSAPP_TOKEN": "secret-token", "WHATSAPP_PHONE_NUMBER_ID": "1098765",
               "WHATSAPP_TEMPLATE_ORDER_UPDATE": "order_update"}
        with patch.dict(os.environ, env), patch("app._run_in_background", side_effect=lambda fn, *a: fn(*a)), \
                patch("requests.post") as post:
            post.return_value.status_code = 200
            self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": "approve"})
            self.assertEqual(post.call_count, 1)
            url = post.call_args.args[0]
            kwargs = post.call_args.kwargs
            self.assertEqual(url, "https://graph.facebook.com/v20.0/1098765/messages")
            self.assertEqual(kwargs["timeout"], 5)
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret-token")
            body = kwargs["json"]
            self.assertEqual(body["to"], f"91{self.CUST_WA}")
            self.assertEqual(body["template"]["name"], "order_update")
            params = [p["text"] for p in body["template"]["components"][0]["parameters"]]
            self.assertEqual(params[0], oid)
            pickup = self.dbm.collection("orders").find_one({"id": oid})["pickup_otp"]
            for p in params:
                self.assertNotIn(order["otp"], p.replace(oid, ""))
                self.assertNotIn(pickup, p.replace(oid, ""))
            # A failing send never breaks the order.
            post.side_effect = RuntimeError("network down")
            res = self._status(oid, "Food Preparation Started")
            self.assertEqual(res.status_code, 200)
        # The customer who did not allow WhatsApp gets nothing.
        self._as("customer")
        self.client.patch("/api/customer/profile", json={"whatsapp_enabled": False})
        self._as("chef")
        with patch.dict(os.environ, env), patch("app._run_in_background", side_effect=lambda fn, *a: fn(*a)), \
                patch("requests.post") as post:
            self._status(oid, "Packing")
            post.assert_not_called()

    # ------------------------------------------------------------------ live "in carts" counts
    def _chef_dish(self, dish_id: int = 101, path: str = "/api/bootstrap") -> dict:
        body = self.client.get(path).get_json()
        return next(d for d in body["dishes"] if d["id"] == dish_id)

    def test_chef_sees_plates_in_carts_and_order_lowers_stock(self) -> None:
        stock_before = self.dbm.collection("food_items").find_one({"id": 101})["availableQty"]
        self._customer()
        self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 101, "qty": 2}]})
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        dish = self._chef_dish()
        self.assertEqual(dish["reservedQty"], 2)
        self.assertEqual(dish["availableQty"], stock_before)  # real stock unchanged by a cart
        self.assertEqual(self._chef_dish(path="/api/dishes")["reservedQty"], 2)
        stock = {s["id"]: s for s in self.client.get("/api/chef/stock").get_json()["stock"]}
        self.assertEqual((stock[101]["reservedQty"], stock[101]["availableQty"]), (2, stock_before))
        # Ananya orders the 2 plates: stock drops by 2 and they are no longer "in carts".
        self.client.post("/api/auth/logout")
        self._customer()
        self.assertEqual(self._order(qty=2, method="COD").status_code, 201)
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        dish = self._chef_dish()
        self.assertEqual((dish["availableQty"], dish["reservedQty"]), (stock_before - 2, 0))

    def test_old_cart_lines_are_not_counted(self) -> None:
        self._customer()
        self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 101, "qty": 3, "updated_at": "2099-01-01T00:00:00+00:00"}]})
        doc = self.dbm.collection("cart").find_one({"user_email": "ananya@emeraldheights.in"})
        self.assertNotEqual(doc["items"][0]["updated_at"], "2099-01-01T00:00:00+00:00")  # the browser cannot set it
        old = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
        self.dbm.collection("cart").update_one({"user_email": "ananya@emeraldheights.in"}, {"$set": {"items": [{**doc["items"][0], "updated_at": old}]}})
        self.client.post("/api/auth/logout")
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        self.assertEqual(self._chef_dish()["reservedQty"], 0)

    def test_customers_never_see_other_carts(self) -> None:
        self._customer()
        self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 101, "qty": 2}]})
        self.client.post("/api/auth/logout")
        reg = self.client.post("/api/auth/register", json={
            "role": "customer", "name": "Kavya Menon", "email": "kavya.cart@emeraldheights.in", "block": "Block C",
            "flat_no": "C-305", "password": "password123", "confirm_password": "password123",
        })
        self.assertIn(reg.status_code, (200, 201), reg.get_json())
        self.client.post("/api/auth/logout")
        self._login("customer", "kavya.cart@emeraldheights.in", "password123")
        body = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(body.get("cart") or [], [])
        self.assertTrue(all("reservedQty" not in d for d in body["dishes"]))
        self.assertTrue(all("reservedQty" not in d for d in self.client.get("/api/dishes").get_json()["dishes"]))
        self.assertEqual(self.client.get("/api/chef/stock").status_code, 403)
        page = self._page()
        self.assertIn("const qtyAvail = getRemainingForCustomer(d);", page)

    # ------------------------------------------------------------------ login with the account's own role
    def test_login_uses_account_role_not_selected_tile(self) -> None:
        res = self._login("customer", "priya.chef@emeraldheights.in", "chef123")
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(res.get_json()["user"]["role"], "chef")
        # The session really is a chef session.
        self.assertEqual(self.client.get("/api/bootstrap").get_json()["sessionUser"]["role"], "chef")
        self.client.post("/api/auth/logout")
        # A wrong password is still the generic error, whatever tile was chosen.
        bad = self._login("customer", "priya.chef@emeraldheights.in", "wrong-pass")
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(bad.get_json()["error"], "Invalid sign-in details.")
        # Disabled accounts stay blocked.
        self.dbm.collection("users").update_one({"email": "priya.chef@emeraldheights.in"}, {"$set": {"active": False}})
        self.assertEqual(self._login("customer", "priya.chef@emeraldheights.in", "chef123").status_code, 403)
        # The page follows the role the server returns.
        js = self._sync_js()
        self.assertIn("selectedLoginRole = res.user.role;", js)

    def test_login_without_role_for_every_demo_account(self) -> None:
        for email, password, role in (
            ("ananya@emeraldheights.in", "customer123", "customer"),
            ("priya.chef@emeraldheights.in", "chef123", "chef"),
            ("arun.delivery@emeraldheights.in", "delivery123", "delivery"),
            ("admin@emeraldheights.in", "Admin@123", "admin"),
        ):
            self.client.post("/api/auth/logout")
            res = self.client.post("/api/auth/login", json={"email": email, "password": password})
            self.assertEqual(res.status_code, 200, (email, res.get_json()))
            self.assertEqual(res.get_json()["user"]["role"], role)
            self.assertEqual(self.client.get("/api/bootstrap").get_json()["sessionUser"]["role"], role)
        # The "admin" name shortcut still works without a role.
        self.client.post("/api/auth/logout")
        res = self.client.post("/api/auth/login", json={"role": "", "username": "admin", "password": "Admin@123"})
        self.assertEqual(res.status_code, 200, res.get_json())
        self.assertEqual(res.get_json()["user"]["role"], "admin")

    def test_login_without_role_wrong_password_and_duplicate_names(self) -> None:
        bad = self.client.post("/api/auth/login", json={"role": "", "email": "priya.chef@emeraldheights.in", "password": "nope-nope"})
        self.assertEqual(bad.status_code, 401)
        self.assertEqual(bad.get_json()["error"], "Invalid sign-in details.")
        # Two accounts (different roles) share a name: signing in by that name asks for the email instead.
        name = self.dbm.collection("users").find_one({"email": "priya.chef@emeraldheights.in"})["name"]
        reg = self.client.post("/api/auth/register", json={
            "role": "customer", "name": name, "email": "priya.resident@emeraldheights.in", "block": "Block C",
            "flat_no": "C-401", "password": "password123", "confirm_password": "password123",
        })
        self.assertIn(reg.status_code, (200, 201), reg.get_json())
        self.client.post("/api/auth/logout")
        dup = self.client.post("/api/auth/login", json={"role": "", "username": name, "password": "chef123"})
        self.assertEqual(dup.status_code, 401)
        self.assertEqual(dup.get_json()["error"], "More than one account matches that name. Please sign in with your email address.")
        self.assertIn('role: "",', self._sync_js())
        self.assertIn('id="loginRoleBlock" class="d-none"', self._page())

    def test_register_as_admin_still_refused(self) -> None:
        res = self.client.post("/api/auth/register", json={
            "role": "admin", "name": "Sneaky Admin", "email": "sneaky@emeraldheights.in", "block": "Block A",
            "flat_no": "A-999", "password": "Str0ng!Pass1", "confirm_password": "Str0ng!Pass1",
        })
        self.assertEqual(res.status_code, 403)
        self.assertIsNone(self.dbm.collection("users").find_one({"email": "sneaky@emeraldheights.in"}))
        page = self._page()
        self.assertIn('document.getElementById("roleTab-admin")?.classList.toggle("d-none", isSignup);', page)
        self.assertIn(".login-role-grid.signup-roles { grid-template-columns: repeat(3, minmax(0, 1fr)); }", page)

    # ------------------------------------------------------------------ banner, delivery summary, dish count, cart badge
    def test_festival_order_now_button_is_readable(self) -> None:
        # "Order Now" used the undefined btn-saffron class: dark text on the dark brown banner.
        full = self._page()
        fn = full[full.index("function renderSeasonalBannerCard("):]
        fn = fn[: fn.index("\n    }\n")]
        self.assertNotIn("btn-saffron", fn)
        self.assertIn('color:#FFFFFF;border:1px solid rgba(255,255,255,0.3);" onclick="orderFestivalOffer(', fn)

    def test_delivery_summary_shows_real_active_order(self) -> None:
        page, js = self._page(), self._sync_js()
        fn = page[page.index("function getActiveDeliveryOrderId("):page.index("function resetRefDeliveryStage(")]
        self.assertNotIn('"#GK1025"', fn)
        self.assertNotIn("window.advanceRefDeliveryStage =", js)
        self.assertIn('<strong id="delCurrentOrderId">None</strong>', page)
        # Arun takes a fresh order: it becomes his current order.
        self._customer()
        order = self._order(method="COD").get_json()["order"]
        self._chef_accepts(order["id"])
        self.client.post("/api/auth/logout")
        self._login("delivery", "arun.delivery@emeraldheights.in", "delivery123")
        self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": order["id"]})
        self.assertEqual(self.client.get("/api/bootstrap").get_json()["deliveryState"]["currentOrderId"], order["id"])
        # Once it is closed it is no longer the current order.
        self.dbm.collection("orders").update_one({"id": order["id"]}, {"$set": {"status": "Delivered"}})
        self.assertNotEqual(self.client.get("/api/bootstrap").get_json()["deliveryState"]["currentOrderId"], order["id"])
        from app import _active_delivery_order_id
        self.assertIsNone(_active_delivery_order_id(self.dbm, "nobody@emeraldheights.in"))

    def test_home_dish_count_counts_all_published_dishes(self) -> None:
        # The count was dishes.length: a chef's session only holds their own dishes, so after logout it read 22.
        self.assertIn("${dishes.filter(d => d.published !== false).length} Dishes", self._page())
        js = self._sync_js()
        start = js.index("window.logoutApp = async function")
        self.assertIn('apiJson("/api/dishes"', js[start:start + 1500])
        # No dish was deleted from the saved data: all 27 (ids 101-127) are still there and published.
        import json as _json
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "local_fallback_db.json"), encoding="utf-8") as fh:
            saved = _json.load(fh)["food_items"]
        self.assertEqual(sorted(d["id"] for d in saved), list(range(101, 128)))
        self.assertTrue(all(d.get("published", True) is not False for d in saved))
        # Visitors get every published dish, in stock or not.
        db_published = [d for d in self.dbm.collection("food_items").find({}) if d.get("published", True) is not False]
        self.assertEqual(len(self.client.get("/api/dishes").get_json()["dishes"]), len(db_published))

    def test_cart_badge_is_total_quantity_and_clears(self) -> None:
        page = self._page()
        self.assertIn("const count = cart.reduce((s, c) => s + (Number(c.qty) || 0), 0);", page)
        logout = page[page.index("function logoutApp()"):page.index("function switchModule(")]
        self.assertIn('["navCartCount", "publicCartBadge"]', logout)
        # The saved cart is emptied by the server once the order is placed.
        self._customer()
        self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 101, "qty": 2}]})
        self.assertEqual(self._order(qty=2, method="COD").status_code, 201)
        self.assertEqual(self.client.get("/api/bootstrap").get_json().get("cart") or [], [])

    def test_public_cards_and_benefits_modal_hide_price(self) -> None:
        # Logged-out visitors should not see prices; logged-in menu cards still do.
        page = self._page()
        card = page[page.index("function editorialDishCardHtml("):page.index("function dishCardHtml(")]
        self.assertIn('${isPublicPreview ? "" : `<span class="fw-bold fs-5 flex-shrink-0" style="color:#1F4D3A;">₹${d.price}</span>`}', card)
        self.assertIn("openHealthyBenefitsModal(${d.id}${isPublicPreview ? ', true' : ''})", card)
        modal = page[page.index("function openHealthyBenefitsModal("):page.index("function getFestivalVisualConfig(")]
        self.assertIn("function openHealthyBenefitsModal(dishId, isPublicPreview)", modal)
        self.assertIn('${isPublicPreview ? "" : `<strong class="fs-4" style="color:#1F4D3A;">₹${d.price}</strong>`}', modal)
        # The landing preview is public; the customer menu is not.
        self.assertIn("editorialDishCardHtml(d, i, true)", page[page.index("function renderLandingPreview("):page.index("function renderHomePage(")])
        self.assertIn("editorialDishCardHtml(d, i, false)", page[page.index("function renderCustomerMenu("):page.index("function renderSearchResultsPage(")])

    def test_public_hero_polish(self) -> None:
        page = self._page()
        hero = page[page.index('<section class="nc-hero"'):page.index("${renderSeasonalBannerCard(promo, false)}")]
        # "Browse Food Menu" used the undefined btn-cta class, so it rendered unstyled.
        self.assertIn('class="btn btn-burgundy px-4" onclick="${isPublic ? "openAuthPortal(\'customer\',\'signin\')"', hero)
        self.assertNotIn("btn-cta", hero)
        self.assertEqual(hero.count('class="nc-hero-stat"'), 3)
        self.assertNotIn("border-start", hero)
        self.assertIn(".nc-hero-stat:first-child { padding-left: 0; border-left: 0; }", page)
        self.assertIn(".nc-hero-photo { filter: brightness(1.08); }", page)
        # The trust label sits inside the photo frame (absolute), not below it. On the community chef
        # photo it is bottom-right so it never covers the chef's face or the pan.
        frame = hero[hero.index('<div class="position-relative rounded-4 overflow-hidden'):]
        self.assertLess(frame.index('class="nc-floating-card nc-floating-card--right"'), frame.index("</div>\n                </div>"))
        self.assertIn("position: absolute; left: 22px; bottom: 22px;", page)
        self.assertIn(".nc-floating-card.nc-floating-card--right { left: auto; right: 22px; }", page)
        self.assertIn('<img src="/static/images/hero/community-chef.jpg" alt="Home chef cooking fresh food in a Gated Community Kitchen"', frame)
        self.assertIn("object-fit:cover; object-position:62% 22%;", frame)
        self.assertTrue((Path(__file__).parent / "static" / "images" / "hero" / "community-chef.jpg").is_file())
        # Empty public cart: no "0" badge.
        self.assertIn('<span class="nc-cart-badge${cartCount ? "" : " d-none"}" id="publicCartBadge">', page)
        self.assertIn('pubCountEl.classList.toggle("d-none", !count);', page)

    # ------------------------------------------------------------------ public landing redesign
    def _public_landing_js(self) -> str:
        page = self._page()
        return page[page.index("// PUBLIC LANDING (logged out only)"):page.index("function renderCommunityShowcaseHtml(")]

    def test_public_landing_replaces_only_the_public_branch(self) -> None:
        page = self._page()
        fn = page[page.index("function renderCommunityShowcaseHtml("):page.index("function renderLandingPreview(")]
        self.assertIn("if (isPublic) return renderPublicLandingHtml();", fn)
        # The logged-in customer home keeps its old sections.
        for marker in ('<section class="nc-hero"', "nc-menu-cust", "editorialDishCardHtml(d, i, isPublic)", "renderSeasonalBannerCard(promo, false)"):
            self.assertIn(marker, fn)
        self.assertIn('mount.innerHTML = renderCommunityShowcaseHtml("public");', page)
        self.assertIn('if (mount) mount.innerHTML = renderCommunityShowcaseHtml("cust");', page)

    def test_public_landing_uses_live_data_and_hides_prices(self) -> None:
        js = self._public_landing_js()
        self.assertNotIn(".price", js)
        self.assertNotIn("₹", js)
        self.assertIn("const chefCount = kitchens.length;", js)  # only kitchens with dishes
        self.assertIn("Log in to see all ${published.length} dishes and order", js)
        self.assertIn("kitchens.map(glKitchenCardHtml)", js)
        self.assertIn('c.verified === true', js)
        # Ratings come from real reviews only (chefRatingInfo); kitchens without any say "New kitchen"; no review counts here.
        self.assertIn("const real = chefRatingInfo(c.kitchen_name);", js)
        self.assertIn('<span class="gl-new-kitchen">New kitchen</span>', js)
        self.assertNotIn("review_count", js)
        # Availability badge from real stock.
        self.assertIn("getRemainingForCustomer(d)", js)
        self.assertIn('left >= 1 && left <= 5 ? ["low", "Only a few left"]', js)
        # Healthy chip = both healthy categories.
        self.assertIn('d.category === "Healthy Foods" || d.category === "Healthy Drinks"', js)
        self.assertIn('aria-pressed="${f === glMenuFilter}"', js)

    def test_public_landing_buttons_and_cart_badge(self) -> None:
        js = self._public_landing_js()
        self.assertGreaterEqual(js.count("openAuthPortal('customer','signin')"), 4)
        self.assertEqual(js.count("openAuthPortal('chef','signup')"), 2)
        self.assertIn('id="publicCartBadge"', js)
        for sid in ("gl-top", "gl-menu", "gl-how", "gl-kitchens", "gl-safety"):
            self.assertIn(f'id="{sid}"', js)

    def test_chef_share_matches_server_commission(self) -> None:
        # The landing says the chef keeps GL_CHEF_SHARE_PCT of every order; the server keeps the rest as commission.
        src = (Path(__file__).parent / "app.py").read_text(encoding="utf-8")
        rate = re.search(r"commission_amt = round\(total \* (0\.\d+)\)", src)
        self.assertIsNotNone(rate)
        share = int(re.search(r"const GL_CHEF_SHARE_PCT = (\d+);", self._page()).group(1))
        self.assertEqual(share, round(100 - float(rate.group(1)) * 100))

    def test_public_landing_css_is_scoped_and_respects_reduced_motion(self) -> None:
        page = self._page()
        css = page[page.index("/* PUBLIC LANDING (logged out only"):page.index("</style>")]
        selectors = re.findall(r"^\s*([^@{}\s/][^{}]*)\{", css, flags=re.M)
        for sel in selectors:
            for part in sel.split(","):
                part = part.strip()
                if not part or re.match(r"^\d+%|^(from|to)$", part):
                    continue  # keyframe steps
                self.assertTrue(part.startswith(".gl-"), part)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)
        self.assertIn(".gl-stage-4 { opacity: 1; transform: none; }", css)
        self.assertIn("animation: gl-stage 12s linear infinite both;", css)
        self.assertTrue((Path(__file__).parent / "static" / "images" / "gck-logo-badge.jpg").is_file())

    # ------------------------------------------------------------------ chef portal fixes
    def test_chef_daily_earnings_count_only_today(self) -> None:
        # "Daily" cards showed all-time totals; yesterday's orders must not count as today's.
        today = datetime.now(INDIA_TZ).strftime("%Y-%m-%d")
        yesterday = (datetime.now(INDIA_TZ) - timedelta(days=1)).strftime("%Y-%m-%d")
        orders = self.dbm.collection("orders")
        orders.delete_many({})
        kitchen = "Priya's Home Kitchen"
        orders.insert_one({"id": "#T1", "chefName": kitchen, "total": 200, "status": "Order Accepted by Home Chef", "order_date": today})
        orders.insert_one({"id": "#T2", "chefName": kitchen, "total": 999, "status": "Cancelled", "order_date": today})
        orders.insert_one({"id": "#T3", "chefName": kitchen, "total": 300, "status": "Order Delivered", "order_date": yesterday})
        orders.insert_one({"id": "#T4", "chefName": "Zoya's Spice Box", "total": 700, "status": "Order Delivered", "order_date": today})
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        ins = self.client.get("/api/chef/insights").get_json()
        daily = ins["daily_earnings"]
        self.assertEqual((daily["total_sales"], daily["platform_commission"], daily["chef_net_earnings"], daily["orders_count"]), (200, 20, 180, 1))
        self.assertEqual(daily["today_sales"], 200)
        # The all-time totals stay available under their own key.
        self.assertEqual((ins["all_time_earnings"]["total_sales"], ins["all_time_earnings"]["orders_count"]), (500, 2))
        boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual(boot["chefInsights"]["daily_earnings"]["total_sales"], 200)
        page = self._page()
        self.assertIn("const todayOrders = chefTodaySalesOrders();", page)
        self.assertIn('setEl("chefEarnOrders", `${de.orders_count} ${de.orders_count === 1 ? "Order" : "Orders"} today`);', page)

    def test_chef_rating_comes_from_real_reviews(self) -> None:
        reviews = self.dbm.collection("reviews")
        reviews.delete_many({})
        # No reviews: rating None / 0 reviews everywhere, although the stored seed rating is still there.
        stored = self.dbm.collection("chefs").find_one({"email": "priya.chef@emeraldheights.in"})
        chefs = {c["kitchen_name"]: c for c in self.client.get("/api/bootstrap").get_json()["chefs"]}
        self.assertTrue(chefs)
        for c in chefs.values():
            self.assertIsNone(c["rating"])
            self.assertEqual(c["review_count"], 0)
        self.assertEqual(self.dbm.collection("chefs").find_one({"email": "priya.chef@emeraldheights.in"}).get("rating"), stored.get("rating"))
        # Two food ratings for Priya (a delivery-only review does not count); Zoya stays unrated.
        reviews.insert_one({"order_id": "#R1", "chef_name": "Priya's Home Kitchen", "food_rating": 4.0, "rating": 4.0})
        reviews.insert_one({"order_id": "#R2", "chef_name": "Priya's Home Kitchen", "food_rating": 5.0, "rating": 5.0})
        reviews.insert_one({"order_id": "#R3", "chef_name": "Priya's Home Kitchen", "food_rating": None, "delivery_rating": 1.0, "rating": 1.0})
        chefs = {c["kitchen_name"]: c for c in self.client.get("/api/bootstrap").get_json()["chefs"]}
        self.assertEqual((chefs["Priya's Home Kitchen"]["rating"], chefs["Priya's Home Kitchen"]["review_count"]), (4.5, 2))
        self.assertIsNone(chefs["Zoya's Spice Box"]["rating"])
        # The chef's own profile and the admin analytics use the same numbers.
        self._login("chef", "priya.chef@emeraldheights.in", "chef123")
        prof = self.client.get("/api/bootstrap").get_json()["chefProfile"]
        self.assertEqual((prof["rating"], prof["review_count"]), (4.5, 2))
        self.client.post("/api/auth/logout")
        self._login("admin", "admin@emeraldheights.in", "Admin@123")
        best = {c["kitchen_name"]: c for c in self.client.get("/api/admin/insights").get_json()["best_chefs"]}
        self.assertEqual(best["Priya's Home Kitchen"]["rating"], 4.5)
        self.assertIsNone(best["Zoya's Spice Box"]["rating"])
        # The page shows "New kitchen" instead of a seed/fallback number, and the feedback card uses the same rating.
        page = self._page()
        self.assertIn('if (!info) return "New kitchen";', page)
        self.assertIn('setEl("chefAvgRatingBadge", chefRatingText(myKitchen));', page)
        self.assertIn("reviews.filter(r => r.food_rating != null && (!myKitchen || r.chef_name === myKitchen))", page)
        self.assertIn("Rating: <strong>${chefRatingText(d.chef)}</strong>", page)
        self.assertNotIn("c.rating ?? 4.9", page)
        self.assertNotIn("c.rating || 4.9", page)

    def test_chef_portal_layout_footer_and_chat_badge(self) -> None:
        page = self._page()
        # Disabled Hand Over explains itself in a visible line.
        self.assertIn("${canHandOver && !hasRider ? `<div class=\"small fw-semibold mt-1 chef-waiting-rider\"", page)
        self.assertIn("Waiting for a delivery partner to accept this order", page)
        # Duplicate tab row hidden; the sidebar still drives it and scrolls as a row on phones.
        self.assertIn('<ul class="nav nav-pills gap-2 mb-4 d-none" id="chefSubTabs" aria-hidden="true">', page)
        self.assertIn("if (tabBtn) tabBtn.click();", page)
        self.assertIn("#chefSidebarNav { display: flex; flex-wrap: nowrap; gap: 0.4rem; overflow-x: auto;", page)
        # Footer: round badge logo and role links.
        footer = page[page.index('<footer class="gck-footer">'):page.index("</footer>", page.index('<footer class="gck-footer">'))]
        self.assertIn('<img src="/static/images/gck-logo-badge.jpg"', footer)
        self.assertNotIn("nc-logo-mark", footer)
        for role, links in {"customer": ["Tonight's menu", "Safety", "My orders"],
                            "chef": ["Orders", "Menu &amp; Add Food", "Kitchen Profile", "Safety"],
                            "delivery": ["My deliveries", "Earnings", "Safety"]}.items():
            start = footer.index(f'data-footer-role="{role}"')
            group = footer[start:footer.index("</span>", start)]
            self.assertEqual(re.findall(r">([^<]+)</a>", group), links)
        self.assertIn("updateFooterLinks();", page)
        # Floating chat badge hidden at 0.
        self.assertIn('badge.classList.toggle("d-none", unreadCount === 0);', page)

    # ------------------------------------------------------------------ one cart, one order per kitchen
    MIXED = [{"id": 101, "qty": 2}, {"id": 105, "qty": 1}, {"id": 102, "qty": 1}, {"id": 113, "qty": 3}]  # Priya 215, Zoya 220, Meera 150

    def _pay(self, cart=None, method: str = "Wallet", **order_fields):
        return self.client.post("/api/sync", json={"action": "place_order", "cart": cart or self.MIXED, "order": {"paymentMethod": method, **order_fields}})

    def _world(self) -> dict:
        """Everything a checkout can change."""
        def rows(name: str, *drop: str) -> list:
            return [{k: v for k, v in d.items() if k not in ("updated_at", *drop)} for d in self.dbm.collection(name).find({})]
        return {
            **{n: rows(n) for n in ("orders", "payments", "notifications", "conversations", "cart", "food_items", "marketing_analytics")},
            "inventory": {d["dish_id"]: d.get("remaining_qty") for d in rows("food_inventory")},
            "customers": rows("customers", "last_checkout_id"),
        }

    def test_mixed_cart_becomes_one_order_per_kitchen_paid_once(self) -> None:
        self._customer()
        before, payments = self._wallet(), self.dbm.collection("payments").count_documents({})
        # The browser claims everything is Priya's: the owner in the database decides.
        claim = {"chef": "Priya's Home Kitchen", "chef_email": "priya.chef@emeraldheights.in"}
        res = self._pay([{**c, **claim, "price": 1} for c in self.MIXED], **claim, total=1)
        self.assertEqual(res.status_code, 201, res.get_json())
        body = res.get_json()
        orders = body["orders"]
        self.assertEqual([(o["chef_email"], [it["id"] for it in o["items"]], o["subtotal"], o["total"]) for o in orders], [
            ("priya.chef@emeraldheights.in", [101, 102], 215, 215),
            ("zoya.chef@emeraldheights.in", [105], 220, 220),
            ("meera.chef@emeraldheights.in", [113], 150, 150),
        ])
        self.assertEqual(body["order"], orders[0])
        self.assertEqual(len({o["id"] for o in orders}), 3)
        self.assertEqual({o["checkout_id"] for o in orders}, {body["checkout_id"]})
        self.assertEqual([(o["checkout_index"], o["checkout_count"]) for o in orders], [(1, 3), (2, 3), (3, 3)])
        self.assertEqual(body["total"], 585)
        self.assertEqual(before - self._wallet(), 585)
        self.assertEqual(body["walletBalance"], self._wallet())
        saved = [self.dbm.collection("orders").find_one({"id": o["id"]}) for o in orders]
        codes = [c for o in saved for c in (o["otp"], o["pickup_otp"])]
        self.assertEqual(len(set(codes)), 6)  # every order has its own two codes
        self.assertTrue(all("pickup_otp" not in o for o in orders))  # those are for the chefs
        self.assertEqual({o["status"] for o in saved}, {"Order Placed"})
        paid = list(self.dbm.collection("payments").find({"checkout_id": body["checkout_id"]}))
        self.assertEqual([(p["order_id"], p["amount"]) for p in paid], [(o["id"], o["total"]) for o in orders])
        self.assertEqual(self.dbm.collection("payments").count_documents({}), payments + 3)
        self.assertEqual(len({c["order_id"] for c in body["conversations"]}), 3)

    def test_coupon_and_fee_are_used_once_and_shares_add_up_exactly(self) -> None:
        app_module = sys.modules["app"]
        self._customer()
        self.dbm.collection("customers").update_one({"email": "ananya@emeraldheights.in"}, {"$set": {"wallet_balance": 9000}})
        code = "SPLIT7"
        with patch.object(app_module, "_sync_dynamic_festival_promotions", return_value=[{"code": code, "discount": 7}]):
            for cart in (self.MIXED, self.MIXED[:2], self.MIXED[:1], [{"id": 113, "qty": 1}, {"id": 105, "qty": 3}, {"id": 206, "qty": 1}]):
                before = self._wallet()
                res = self._pay(cart, promoCode=code)
                self.assertEqual(res.status_code, 201, res.get_json())
                orders = res.get_json()["orders"]
                subtotal = sum(self.dbm.collection("food_items").find_one({"id": c["id"]})["price"] * c["qty"] for c in cart)
                discount = math.floor(subtotal * 7 / 100 + 0.5)
                self.assertEqual(sum(o["subtotal"] for o in orders), subtotal)
                self.assertEqual(sum(o["discount"] for o in orders), discount)
                self.assertEqual(before - self._wallet(), subtotal - discount)
                self.assertTrue(all(o["total"] == o["subtotal"] - o["discount"] for o in orders))
                self.assertEqual(sum(o["delivery_charge"] for o in orders), 25)
                self.assertEqual(sum(o["delivery_commission"] for o in orders), 20)
        # No share is ever negative or larger than its own order, whatever the prices.
        rnd = random.Random(1)
        for _ in range(3000):
            subs = [rnd.randint(1, 400) for _ in range(rnd.randint(1, 6))]
            whole = app_module._round_half_up(sum(subs) * rnd.randint(0, 90) / 100)
            parts = app_module._split_by_weight(whole, subs)
            self.assertEqual(sum(parts), whole)
            self.assertTrue(all(0 <= p <= s for p, s in zip(parts, subs)), (subs, whole, parts))

    def test_rider_keeps_the_fee_share_of_a_linked_order(self) -> None:
        self._as("customer")
        priya = self._pay(method="COD").get_json()["orders"][0]
        self._as("chef")
        self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": priya["id"], "decision": "approve"})
        for step in ("Food Preparation Started", "Packing"):
            self.assertEqual(self._status(priya["id"], step).status_code, 200)
        self._as("delivery")
        res = self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": priya["id"]})
        self.assertEqual(res.status_code, 200, res.get_json())
        for key in ("delivery_charge", "delivery_commission"):
            self.assertEqual(res.get_json()["order"][key], priya[key])

    def test_each_chef_has_only_their_own_order_and_a_reject_refunds_only_that_one(self) -> None:
        self._as("customer")
        start = self._wallet()
        stock = lambda i: self.dbm.collection("food_items").find_one({"id": i})["availableQty"]
        biryani, idli = stock(105), stock(101)
        priya, zoya, meera = self._pay().get_json()["orders"]
        for who, own, other in (("chef", priya, zoya), ("zoya", zoya, priya)):
            self._as(who)
            for path in ("/api/bootstrap", "/api/orders"):
                seen = {o["id"] for o in self.client.get(path).get_json()["orders"]}
                self.assertEqual(seen & {priya["id"], zoya["id"], meera["id"]}, {own["id"]}, (who, path))
            self.assertTrue(any(own["id"] in t for t in self._titles()))
            self.assertFalse(any(other["id"] in t for t in self._titles()))
            for decision in ("approve", "reject"):
                res = self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": other["id"], "decision": decision})
                self.assertEqual(res.status_code, 403, res.get_json())
            self.assertEqual(self._status(other["id"], "Order Accepted by Home Chef").status_code, 403)
        # Zoya rejects hers: only that order is closed and refunded, and only her stock comes back.
        res = self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": zoya["id"], "decision": "reject", "reason": "No gas"})
        self.assertEqual(res.status_code, 200, res.get_json())
        state = lambda o: self.dbm.collection("orders").find_one({"id": o["id"]})
        self.assertEqual((state(zoya)["status"], state(zoya)["paymentStatus"]), ("Rejected by Home Chef", "Refunded to Wallet"))
        self.assertEqual(self._wallet(), start - priya["total"] - meera["total"])
        self.assertEqual((stock(105), stock(101)), (biryani, idli - 2))
        self.assertEqual((state(priya)["status"], state(meera)["status"]), ("Order Placed", "Order Placed"))
        # The others go on, each with its own codes.
        self._as("chef")
        self.assertEqual(self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": priya["id"], "decision": "approve"}).status_code, 200)
        self.assertEqual(self._status(priya["id"], "Food Preparation Started").status_code, 200)
        self.assertEqual(state(meera)["status"], "Order Placed")
        # The customer cancels the last one: the refunds add up to what was paid for them.
        self._as("customer")
        self.assertEqual(self.client.post(f"/api/orders/{quote(meera['id'], safe='')}/cancel").status_code, 200)
        self.assertEqual(self._wallet(), start - priya["total"])

    def test_checkout_is_all_or_nothing(self) -> None:
        self._customer()
        self.client.post("/api/sync", json={"action": "update_cart", "cart": self.MIXED})
        before = self._world()
        samosas = self.dbm.collection("food_items").find_one({"id": 113})["availableQty"]
        # One dish is short (it is the last one looked at).
        res = self._pay([*self.MIXED[:3], {"id": 113, "qty": samosas + 1}])
        self.assertEqual(res.status_code, 400)
        self.assertIn("Only", res.get_json()["error"])
        self.assertEqual(self._world(), before)
        # The wallet is short.
        self.dbm.collection("customers").update_one({"email": "ananya@emeraldheights.in"}, {"$set": {"wallet_balance": 584}})
        poor = self._world()
        res = self._pay()
        self.assertEqual((res.status_code, res.get_json()["error"]), (400, "Insufficient Wallet Balance"))
        self.assertEqual(self._world(), poor)
        self.dbm.collection("customers").update_one({"email": "ananya@emeraldheights.in"}, {"$set": {"wallet_balance": before["customers"][0]["wallet_balance"]}})
        # The last portion goes while the stock is being taken, or saving fails half-way.
        before = self._world()
        cls = type(self.dbm.collection("orders"))
        real_insert, real_update = cls.insert_one, cls.update_one
        for name, nth in (("orders", 2), ("orders", 3), ("payments", 1), ("payments", 3)):
            seen = []

            def broken_insert(col, doc, _name=name, _nth=nth, _seen=seen):
                if col.name == _name:
                    _seen.append(1)
                    if len(_seen) == _nth:
                        raise RuntimeError("disk full")
                return real_insert(col, doc)

            with patch.object(cls, "insert_one", broken_insert), self.assertLogs("gck.app", "ERROR"):
                res = self._pay(checkout_key="failing-checkout-0001")
            self.assertEqual(res.status_code, 500, res.get_json())
            self.assertIn("No money was taken", res.get_json()["error"])
            self.assertEqual(self._world(), before, (name, nth))

        def sold_meanwhile(col, filt, update, upsert=False):
            if col.name == "food_items" and filt.get("id") == 113 and "availableQty" in filt:
                filt = {**filt, "availableQty": -1}
            return real_update(col, filt, update, upsert)

        with patch.object(cls, "update_one", sold_meanwhile):
            res = self._pay()
        self.assertEqual(res.status_code, 409)
        self.assertEqual(self._world(), before)
        # After a failure the same Pay attempt can be repeated.
        self.assertEqual(self._pay(checkout_key="failing-checkout-0001").status_code, 201)

    def test_paying_twice_places_the_order_once(self) -> None:
        self._customer()
        self.dbm.collection("food_items").update_one({"id": 113}, {"$set": {"availableQty": 3}})  # the first click takes the last ones
        count = self.dbm.collection("orders").count_documents({})
        start = self._wallet()
        key = "double-click-key-0001"
        clients = [self.app.test_client() for _ in range(6)]
        for c in clients:
            c.post("/api/auth/login", json={"role": "customer", "email": "ananya@emeraldheights.in", "password": "customer123"})
        gate, answers = threading.Barrier(6), []

        def click(c) -> None:
            gate.wait()
            answers.append(c.post("/api/sync", json={"action": "place_order", "cart": self.MIXED, "order": {"paymentMethod": "Wallet", "checkout_key": key}}))

        threads = [threading.Thread(target=click, args=(c,)) for c in clients]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(a.status_code for a in answers), [200] * 5 + [201])
        self.assertEqual(len({tuple(o["id"] for o in a.get_json()["orders"]) for a in answers}), 1)
        self.assertEqual(self.dbm.collection("orders").count_documents({}), count + 3)
        self.assertEqual(start - self._wallet(), 585)
        # A second server process does not share the lock: the id written on the customer stops it.
        app_module = sys.modules["app"]
        with patch.object(app_module, "_find_checkout", return_value=[]):
            res = self._pay(self.MIXED[:2], checkout_key=key)
        self.assertEqual(res.status_code, 409, res.get_json())
        self.assertEqual(self.dbm.collection("orders").count_documents({}), count + 3)
        # A new Pay attempt is a new order, and another customer cannot read this one with the same key.
        self.assertEqual(self._pay(self.MIXED[:2], checkout_key="another-attempt-0002").status_code, 201)
        self.assertNotEqual(app_module._checkout_id({"email": "a@x.in"}, key), app_module._checkout_id({"email": "b@x.in"}, key))

    def test_bulk_order_with_two_kitchens_is_split_too(self) -> None:
        self._customer()
        stock = self.dbm.collection("food_items").find_one({"id": 105})["availableQty"]
        res = self.client.post("/api/sync", json={"action": "place_order", "cart": [], "order": {
            "order_type": "bulk", "event_date": "2027-01-10", "paymentMethod": "COD", "items": [{"id": 101, "qty": 11}, {"id": 105, "qty": 10}]}})
        self.assertEqual(res.status_code, 201, res.get_json())
        orders = res.get_json()["orders"]
        self.assertEqual([o["chef_email"] for o in orders], ["priya.chef@emeraldheights.in", "zoya.chef@emeraldheights.in"])
        self.assertTrue(all(o["id"].startswith("#BLK") and "2027-01-10" in o["itemsSummary"] for o in orders))
        self.assertEqual(sum(o["total"] for o in orders), math.floor((65 * 11 + 220 * 10) * 0.9 + 0.5))
        self.assertEqual(self.dbm.collection("food_items").find_one({"id": 105})["availableQty"], stock)

    def test_checkout_does_not_touch_old_orders(self) -> None:
        self._customer()
        self._old_mixed_order()
        old = [dict(o) for o in self.dbm.collection("orders").find({})]
        self.assertEqual(self._pay().status_code, 201)
        ids = [o["id"] for o in old]
        self.assertEqual([dict(o) for o in self.dbm.collection("orders").find({"id": {"$in": ids}})], old)
        seen = {o["id"] for o in self.client.get("/api/orders").get_json()["orders"]}
        self.assertTrue({o["id"] for o in old if o.get("customerEmail") == "ananya@emeraldheights.in"} <= seen)

    # ------------------------------------------------------------------ orders from before the split
    def _old_mixed_order(self, priya_qty: int = 1) -> dict:
        """An order from before checkout made one order per kitchen: Priya's Dosa (102) plus one Zoya's Biryani (105).
        It cannot be placed any more, so Zoya's line is written into the database. Needs a signed-in customer."""
        res = self.client.post("/api/sync", json={"action": "place_order", "cart": [{"id": 102, "qty": priya_qty}], "order": {"paymentMethod": "Wallet"}})
        self.assertEqual(res.status_code, 201, res.get_json())
        order = res.get_json()["order"]
        dish = self.dbm.collection("food_items").find_one({"id": 105})
        self.assertEqual(dish["chef_email"], "zoya.chef@emeraldheights.in")
        total = order["total"] + dish["price"]
        line = {"id": 105, "name": dish["name"], "qty": 1, "price": dish["price"], "subtotal": dish["price"],
                "chef": dish["chef"], "chef_email": dish["chef_email"]}
        self.dbm.collection("orders").update_one({"id": order["id"]}, {"$set": {
            "items": order["items"] + [line], "itemsSummary": f"{order['itemsSummary']}, 1x {dish['name']}", "subtotal": total,
            "total": total, "platform_commission": round(total * 0.10), "chef_net_earning": total - round(total * 0.10),
        }})
        return self.dbm.collection("orders").find_one({"id": order["id"]})

    def test_order_with_several_dishes_of_one_kitchen_is_accepted(self) -> None:
        self._customer()
        # The browser names two kitchens, but both dishes are Priya's in the database.
        res = self.client.post("/api/sync", json={"action": "place_order", "order": {"paymentMethod": "COD"},
                                                  "cart": [{"id": 101, "qty": 1, "chef_email": "zoya.chef@emeraldheights.in"}, {"id": 102, "qty": 1}]})
        self.assertEqual(res.status_code, 201, res.get_json())
        self.assertEqual({it["chef_email"] for it in res.get_json()["order"]["items"]}, {"priya.chef@emeraldheights.in"})

    def test_old_mixed_order_opens_for_everyone_but_only_its_own_kitchen_can_change_it(self) -> None:
        self._as("customer")
        oid = self._old_mixed_order()["id"]
        for who in ("customer", "zoya", "chef", "admin"):
            self._as(who)
            for path in ("/api/bootstrap", "/api/orders"):
                res = self.client.get(path)
                self.assertEqual(res.status_code, 200)
                order = next(o for o in res.get_json()["orders"] if o["id"] == oid)
                self.assertEqual(len(order["items"]), 2)
        saved = self.dbm.collection("orders").find_one({"id": oid})
        self._as("zoya")  # has a dish in it, but it is Priya's order
        for decision in ("approve", "reject"):
            res = self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": decision})
            self.assertEqual(res.status_code, 403, res.get_json())
        for status in ("Order Accepted by Home Chef", "Rejected by Home Chef"):
            self.assertEqual(self._status(oid, status).status_code, 403)
            self.assertEqual(self.client.patch(f"/api/orders/{quote(oid, safe='')}/status", json={"status": status}).status_code, 403)
        self.assertEqual(self.dbm.collection("orders").find_one({"id": oid}), saved)
        self._as("chef")
        self.assertEqual(self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": "approve"}).status_code, 200)
        self.assertEqual(self._status(oid, "Food Preparation Started").status_code, 200)

    def test_page_mixes_kitchens_groups_them_and_pays_once(self) -> None:
        page, js = self._page(), self._sync_js()
        for gone in ("kitchenSwitchDialog", "withOneKitchen", "cartKitchens", "Clear it and add this dish", "one kitchen per order"):
            self.assertNotIn(gone, page + js, gone)

        def body(src: str, start_at: str, end: str) -> str:
            start = src.index(start_at)
            return src[start:src.index(end, start)]

        # Cart and checkout: the dishes stand under their kitchen's name.
        for fn in ("renderCart", "renderCheckoutPage"):
            code = body(page, f"function {fn}(", "\n    }\n")
            self.assertIn("cartByKitchen()", code, fn)
            self.assertIn("${k.name}", code, fn)
        # My Orders, tracking and the success page say which part of the checkout an order is.
        self.assertIn("`Order ${o.checkout_index} of ${o.checkout_count} &middot; ${o.chefName}`", page)
        self.assertIn("linkedOrderLabel(o)", body(page, "function renderOrdersViews(", "\n    }\n"))
        self.assertIn("linkedOrderLabel(ord)", body(page, "function renderTrackingPage(", "\n    }\n"))
        # Pay is locked while an order is sent, and every attempt has its own key.
        pay = body(js, "window.placeFinalOrder = async function", "\n  };\n")
        self.assertIn("if (placingOrder) return;", pay)
        self.assertIn("checkout_key: checkoutKey(", pay)
        self.assertIn("linkedOrderLabel(o)", pay)
        self.assertIn('id="placeOrderBtn"', page)
        self.assertEqual(js.count('action: "place_order"'), js.count("await sendOrderOnce("))

    def test_customers_see_no_delivery_amount_added_to_an_order(self) -> None:
        # Delivery is free for customers: "(+₹12 delivery)" next to the total looked like an extra charge.
        page = self._page()
        self.assertNotRegex(page + self._sync_js(), r"\(\+\s*₹[^)]*delivery\)")
        for fn in ("renderTrackingPage", "renderCart", "renderCheckoutPage"):
            start = page.index(f"function {fn}(")
            self.assertNotIn("delivery_charge", page[start:page.index("\n    }\n", start)], fn)
        start = page.index('getElementById("customerOrdersList")')
        self.assertNotIn("delivery_charge", page[start:page.index('getElementById("customerCommunityReviews")', start)])

    def test_admin_ledger_counts_free_delivery_as_a_cost(self) -> None:
        # The uncollected delivery fee was added to gross revenue and its margin to the platform's income.
        page = self._page()
        start = page.index('const revLedgerBody = document.getElementById("adminRevenueLedgerBody")')
        ledger = page[start:page.index("adminRatingsSummaryBanner", start)]
        self.assertNotIn("delivery_charges", ledger)
        self.assertIn("const totPlatNet = platComm - delNet + chefSubR + custSubR;", ledger)
        self.assertIn("const totGross = foodSales + chefSubR + custSubR;", ledger)
        self.assertIn("(chefNet + delNet)", ledger)  # what partners earn is unchanged

    # ------------------------------------------------------------------ hosting on Render
    def test_seeded_admin_uses_the_password_from_the_environment(self) -> None:
        for value, works, refused in (("Str0ng-from-env", "Str0ng-from-env", "Admin@123"), ("", "Admin@123", "Str0ng-from-env")):
            with patch.dict(os.environ, {"ADMIN_DEFAULT_PASSWORD": value}):
                client = create_app(db_manager=reset_db_manager_for_tests()).test_client()
            for password, code in ((refused, 401), (works, 200)):
                res = client.post("/api/auth/login", json={"role": "admin", "email": "admin@emeraldheights.in", "password": password})
                self.assertEqual(res.status_code, code, (value, password))

    def test_demo_accounts_use_the_password_from_the_environment(self) -> None:
        with patch.dict(os.environ, {"DEMO_PASSWORD": "Dem0-from-env"}):
            client = create_app(db_manager=DatabaseManager(persist_fallback=False)).test_client()
        accounts = (("ananya", "customer123"), ("rohan", "customer123"), ("priya.chef", "chef123"), ("zoya.chef", "chef123"),
                    ("antony.chef", "chef123"), ("safreen.chef", "chef123"), ("arun.delivery", "delivery123"))
        for name, public in accounts:
            for password, code in (("Dem0-from-env", 200), (public, 401)):
                res = client.post("/api/auth/login", json={"role": "", "email": f"{name}@emeraldheights.in", "password": password})
                self.assertEqual(res.status_code, code, (name, code))

    def test_render_stops_when_a_password_is_missing(self) -> None:
        both = {"ADMIN_DEFAULT_PASSWORD": "Adm1n-private", "DEMO_PASSWORD": "Dem0-private"}
        for missing in (("ADMIN_DEFAULT_PASSWORD",), ("DEMO_PASSWORD",), tuple(both)):
            for empty in ("", "  "):
                env = {"RENDER": "true", **both, **{name: empty for name in missing}}
                with patch.dict(os.environ, env), patch("db.MongoClient") as mongo, self.assertRaises(RuntimeError) as stop:
                    DatabaseManager(persist_fallback=False)
                mongo.assert_not_called()  # stops before anything is seeded
                for name, value in both.items():
                    self.assertEqual(name in str(stop.exception), name in missing)
                    self.assertNotIn(value, str(stop.exception))

    def test_docs_say_demo_passwords_are_for_local_use_only(self) -> None:
        for name in ("README.md", "guide.txt", "SETUP_AND_RUN_GUIDE.md"):
            text = Path(__file__).with_name(name).read_text(encoding="utf-8")
            self.assertIn("demo passwords are for local use only", text, name)

    def test_admin_password_is_not_in_the_docs(self) -> None:
        for name in ("README.md", "guide.txt", "SETUP_AND_RUN_GUIDE.md", ".env.example"):
            self.assertNotIn("Admin@123", Path(__file__).with_name(name).read_text(encoding="utf-8"), name)

    def test_sign_in_limit_counts_each_visitor_only_behind_render(self) -> None:
        def attempts(client, ip: str, count: int, tag: str) -> list:
            return [client.post("/api/auth/login", headers={"X-Forwarded-For": ip},
                                json={"role": "customer", "email": f"{tag}{i}@x.in", "password": "wrong-pass"}).status_code for i in range(count)]

        with patch.dict(os.environ, {"RENDER": "true"}):
            client = create_app(db_manager=self.dbm).test_client()
        self.assertEqual(attempts(client, "203.0.113.1", 21, "a")[-1], 429)
        self.assertNotIn(429, attempts(client, "203.0.113.2", 3, "b"))  # another visitor is not locked out
        # The proxy adds the last address; what a visitor writes in front of it does not help.
        self.assertEqual(attempts(client, "198.51.100.9, 203.0.113.1", 1, "c"), [429])
        # Without RENDER the header is ignored, so changing it does not reset the limit.
        codes = [attempts(self.client, f"203.0.113.{i}", 1, f"d{i}-")[0] for i in range(21)]
        self.assertEqual(codes[-1], 429)

    def test_proxy_count_comes_from_the_environment(self) -> None:
        def seen(count: str, forwarded: str, render: str = "true") -> str:
            with patch.dict(os.environ, {"RENDER": render, "PROXY_COUNT": count, "LOG_PROXY_INFO": "1"}):
                client = create_app(db_manager=self.dbm).test_client()
            with self.assertLogs("gck.app", "INFO") as logs:
                client.post("/api/auth/login", headers={"X-Forwarded-For": forwarded}, json={})
            return logs.output[0].rsplit("remote_addr=", 1)[1]

        chain = "203.0.113.7, 198.51.100.2, 198.51.100.3"
        self.assertEqual(seen("", chain), "198.51.100.3")  # default: 1
        self.assertEqual(seen("1", chain), "198.51.100.3")
        self.assertEqual(seen("3", chain), "203.0.113.7")
        self.assertEqual(seen("3", chain, render=""), "127.0.0.1")  # only used on Render
        for bad in ("three", "-1", "1.5"):
            with patch.dict(os.environ, {"RENDER": "true", "PROXY_COUNT": bad}), self.assertRaisesRegex(RuntimeError, "PROXY_COUNT"):
                create_app(db_manager=self.dbm)

    def test_proxy_info_log_has_addresses_only_and_is_off_by_default(self) -> None:
        def attempt(flag: str, forwarded: str, password: str = "s3cret-pass") -> list:
            with patch.dict(os.environ, {"RENDER": "true", "LOG_PROXY_INFO": flag}):
                client = create_app(db_manager=self.dbm).test_client()
            client.set_cookie("probe", "cookie-value")
            with self.assertLogs("gck.app", "INFO") as logs:
                logging.getLogger("gck.app").info("marker")  # assertLogs needs at least one line
                client.post("/api/auth/login", headers={"X-Forwarded-For": forwarded},
                            json={"role": "customer", "email": "someone@x.in", "password": password})
            return [r.getMessage() for r in logs.records][1:]

        self.assertEqual(attempt("1", "203.0.113.7, 198.51.100.3"), [
            "Login proxy info | x_forwarded_for=203.0.113.7, 198.51.100.3"
            " | original_remote_addr=127.0.0.1 | remote_addr=198.51.100.3"])
        # Text that a visitor writes in the header is not logged either.
        self.assertEqual(attempt("1", "someone@x.in, 198.51.100.3"), [
            "Login proxy info | x_forwarded_for=not-an-ip, 198.51.100.3"
            " | original_remote_addr=127.0.0.1 | remote_addr=198.51.100.3"])
        for off in ("", "0"):
            self.assertEqual(attempt(off, "203.0.113.7"), [])

    def test_render_stops_when_mongodb_is_not_connected(self) -> None:
        cases = (
            ({"GCK_FORCE_LOCAL_DB": "", "MONGO_URI": ""}, "MONGO_URI is not set"),
            ({"GCK_FORCE_LOCAL_DB": "1"}, "GCK_FORCE_LOCAL_DB"),
            ({"GCK_FORCE_LOCAL_DB": "", "MONGO_URI": "mongodb://user:s3cret@db.invalid/"}, "timed out"),
        )
        ping = patch("db.MongoClient", side_effect=ServerSelectionTimeoutError("timed out"))
        for env, reason in cases:
            with patch.dict(os.environ, {"RENDER": "true", "ADMIN_DEFAULT_PASSWORD": "a-pass", "DEMO_PASSWORD": "d-pass", **env}), ping, self.assertRaises(RuntimeError) as stop:
                DatabaseManager(persist_fallback=False)
            self.assertIn("MongoDB is not connected", str(stop.exception))
            self.assertIn(reason, str(stop.exception))
            self.assertNotIn("s3cret", str(stop.exception))
        # On your own computer the local fallback still works.
        with patch.dict(os.environ, {"GCK_FORCE_LOCAL_DB": "", "MONGO_URI": ""}):
            self.assertEqual(DatabaseManager(persist_fallback=False).mode, "local_fallback")

    def test_private_files_are_ignored_by_git(self) -> None:
        rules = Path(__file__).with_name(".gitignore").read_text(encoding="utf-8").splitlines()
        for rule in (".env", ".venv/", "local_fallback_db*.json"):
            self.assertIn(rule, rules)

    def test_kitchen_name_is_shown_wherever_a_dish_is_shown(self) -> None:
        page, js = self._page(), self._sync_js()

        def body(name: str) -> str:
            start = page.index(f"function {name}(")
            return page[start:page.index("\n    }\n", start)]

        # Both cards and the benefits popup share one line, built from the dish's own data.
        line = body("dishChefLineHtml")
        self.assertIn('d.chef || "Community Chef"', line)
        self.assertIn("${chefName} &middot; ${flatText}", line)
        self.assertIn("gck-wrap", line)
        for fn in ("editorialDishCardHtml", "healthyDishCardHtml", "openHealthyBenefitsModal"):
            self.assertIn("${dishChefLineHtml(d, ", body(fn), fn)
            self.assertNotIn("Safreen", body(fn))
        for fn in ("glDishCardHtml", "renderFoodDetailsPage"):
            self.assertRegex(body(fn), r"\$\{(glEsc\()?d\.chef\b", fn)
        for fn in ("renderCart", "renderCheckoutPage"):  # as the heading above each kitchen's dishes
            self.assertIn("${k.name}", body(fn), fn)
        self.assertIn('${it.chef || o.chefName || "Home Kitchen"}', body("renderOrdersViews"))
        self.assertIn("Home Kitchen:</span>", js)
        # Long names wrap.
        self.assertIn(".gck-wrap { min-width: 0; overflow-wrap: anywhere; }", page)
        self.assertNotIn("text-truncate", body("renderOrdersViews"))

    def test_one_sales_rule_cards_chart_demand_top_items_agree(self) -> None:
        # A mixed cart (Priya's Dosa + Zoya's Biryani) used to count in the chart but not in the cards/demand/top items.
        self.dbm.collection("orders").delete_many({})
        self._customer()
        mixed = self._old_mixed_order(priya_qty=3)
        res = self._order(qty=2)  # 2x Idly, Priya only
        self.assertEqual(res.status_code, 201, res.get_json())
        idly_order = res.get_json()["order"]
        res = self._order(qty=5)  # rejected below: never a sale
        rejected_id = res.get_json()["order"]["id"]
        self._chef_accepts(idly_order["id"], upto="Food Ready for Delivery")
        res = self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": rejected_id, "decision": "reject"})
        self.assertEqual(res.status_code, 200, res.get_json())

        dosa = self.dbm.collection("food_items").find_one({"id": 102})
        expected_total = dosa["price"] * 3 + idly_order["total"]
        ins = self.client.get("/api/chef/insights").get_json()
        today = datetime.now(INDIA_TZ).strftime("%Y-%m-%d")
        cards = ins["daily_earnings"]
        chart_gross = sum(d["gross"] for d in ins["sales_by_day"] if d["date"] == today)
        chart_net = sum(d["net"] for d in ins["sales_by_day"] if d["date"] == today)
        top_total = sum(t["revenue"] for t in ins["top_revenue_items"])
        demand_total = sum(d["revenue"] for d in ins["demand_prediction"])
        self.assertEqual(cards["total_sales"], expected_total)
        self.assertEqual((chart_gross, top_total, demand_total, ins["all_time_earnings"]["total_sales"]), (expected_total,) * 4)
        self.assertEqual(chart_net, cards["chef_net_earnings"])
        self.assertEqual(cards["orders_count"], 2)
        top = {t["dish_name"]: t["qty_sold"] for t in ins["top_revenue_items"] if t["qty_sold"]}
        demand = {d["dish_name"]: d["historical_orders"] for d in ins["demand_prediction"] if d["historical_orders"]}
        idly = self.dbm.collection("food_items").find_one({"id": 101})["name"]
        self.assertEqual(top, {dosa["name"]: 3, idly: 2})  # the rejected 5x Idly and Zoya's Biryani are not Priya's sales
        self.assertEqual(demand, top)
        self.assertNotEqual(mixed["chefName"], "")
        # The chart is drawn from that same server list.
        self.assertIn("((chefInsightsData && chefInsightsData.sales_by_day) || []).forEach(s => {", self._page())

    def test_status_history_records_a_real_time_per_stage(self) -> None:
        order = self._new_order()
        oid = order["id"]
        self.assertEqual([h["status"] for h in order["status_history"]], ["Order Placed"])
        self._as("chef")
        self.client.post("/api/sync", json={"action": "chef_order_decision", "orderId": oid, "decision": "approve"})
        for step in ("Food Preparation Started", "Packing"):
            self.assertEqual(self._status(oid, step).status_code, 200)
        self._as("delivery")
        self.client.post("/api/sync", json={"action": "delivery_accept_order", "orderId": oid})
        self._as("chef")
        self.assertEqual(self._status(oid, "Food Ready for Delivery").status_code, 200)
        code = next(o for o in self.client.get("/api/orders").get_json()["orders"] if o["id"] == oid)["pickup_otp"]
        self._as("delivery")
        self.assertEqual(self.client.post("/api/sync", json={"action": "verify_pickup_otp", "orderId": oid, "otp": code}).status_code, 200)
        self.assertEqual(self._status(oid, "Out for Delivery").status_code, 200)
        self.assertEqual(self.client.post("/api/sync", json={"action": "verify_delivery_otp", "orderId": oid, "otp": order["otp"]}).status_code, 200)
        self._as("customer")
        mine = next(o for o in self.client.get("/api/orders").get_json()["orders"] if o["id"] == oid)
        history = mine["status_history"]
        self.assertEqual([h["status"] for h in history], [
            "Order Placed", "Order Accepted by Home Chef", "Food Preparation Started", "Packing",
            "Food Ready for Delivery", "Handed to Delivery Partner", "Out for Delivery", "Order Delivered"])
        stamps = [datetime.fromisoformat(h["at"]) for h in history]
        self.assertEqual(stamps, sorted(stamps))
        # Later stages carry their own time, never the order-placed time.
        self.assertTrue(all(h["at"] != history[0]["at"] for h in history[1:]))
        self.assertTrue(mine.get("eta_at"))  # the server-picked ETA (pickup + 15 min) is exact
        # A cancelled order records the cancellation too.
        other = self._new_order()
        self.assertEqual(self.client.post(f"/api/orders/{quote(other['id'], safe='')}/cancel").status_code, 200)
        doc = self.dbm.collection("orders").find_one({"id": other["id"]})
        self.assertEqual([h["status"] for h in doc["status_history"]], ["Order Placed", "Cancelled"])

    def test_customer_header_and_tracking_page(self) -> None:
        page = self._page()
        header = page[page.index('<nav class="navbar navbar-expand-lg nc-header gck-navbar sticky-top">'):page.index("</nav>", page.index("gck-navbar sticky-top"))]
        # One row: the four page links, bell, cart, profile menu. No sidebar duplicates, role pills, Safety or Switch Account button.
        links = re.findall(r'class="cust-nav-link[^"]*" id="cnav-[a-z]+"[^>]*>([^<]+)</button>', header)
        self.assertEqual(links, ["Food Menu", "Healthy Food", "Festival Offers", "Community"])
        for gone in ('id="navOrdersBtn"', 'id="nav-customer"', 'id="nav-about"', ">Switch Account</button>", "module-pill", 'id="cnav-tracking"'):
            self.assertNotIn(gone, header)
        self.assertIn('class="nc-container d-flex flex-nowrap align-items-center gap-2 gck-header-row"', header)
        menu = header[header.index('<ul class="dropdown-menu'):header.index("</ul>")]
        for item in ('id="navMenuName"', 'id="navMenuFlat"', ">Profile</button>", 'id="navWalletBalance"', ">Switch account</button>", ">Log out</button>"):
            self.assertIn(item, menu)
        # Role pills are gone everywhere; the admin console has "Preview resident site" instead.
        admin = page[page.index('<section id="module-admin"'):]
        self.assertIn('id="adminPreviewSiteBtn" onclick="startAdminPreview()"', admin[:4000])
        self.assertNotIn('class="module-pill', page)
        # Zero badges are hidden.
        self.assertIn('<span class="nc-cart-badge d-none" id="navCartCount">0</span>', header)
        self.assertIn('<span class="nc-cart-badge d-none" id="navNotifCount">0</span>', header)
        self.assertIn('navCountEl.classList.toggle("d-none", !count);', page)
        self.assertIn('el.classList.toggle("d-none", unread === 0);', page)
        # Tracking: title, ETA/plain subtitle, summary card, per-stage times from status_history, kitchens, OTP hidden for admin.
        self.assertIn('<h2 class="fw-bold mb-0">Track your order</h2>', page)
        self.assertIn("`Arriving in about ${etaMin} min`", page)
        self.assertIn("history.forEach(h => { if (h && h.at) stageAt[getStageIndex(h.status)] = h.at; });", page)
        self.assertIn('const atText = stageAt[i] ? fmtAt(stageAt[i]) : "—";', page)
        self.assertNotIn("(stageName === \"Order Placed\" ? ord.created_at", page)
        self.assertIn("Share this code only at your door", page)
        self.assertIn("Hidden (customer only)", page)
        self.assertIn("onclick=\"openOrderWhatsApp('${ord.id}', '${k.email}')\"", page)
        self.assertIn('${o.id} · ${TRACK_SHORT_STAGE[getStageIndex(o.status)]}', page)

    def test_whatsapp_link_per_kitchen_of_a_mixed_order(self) -> None:
        for email in ("priya.chef@emeraldheights.in", "zoya.chef@emeraldheights.in"):
            self.dbm.collection("chefs").update_one({"email": email}, {"$set": {"whatsapp_enabled": True, "whatsapp_number": "+9190000000" + ("01" if "priya" in email else "02")}})
        self.dbm.collection("customers").update_one({"email": "ananya@emeraldheights.in"}, {"$set": {"whatsapp_enabled": True, "whatsapp_number": "+919000000099"}})
        self._customer()
        oid = quote(self._old_mixed_order()["id"], safe="")
        zoya = self.client.get(f"/api/orders/{oid}/whatsapp?chef=zoya.chef@emeraldheights.in").get_json()["link"]
        priya = self.client.get(f"/api/orders/{oid}/whatsapp?chef=priya.chef@emeraldheights.in").get_json()["link"]
        self.assertIn("wa.me/919000000002", zoya)
        self.assertIn("Zoya", zoya)
        self.assertIn("wa.me/919000000001", priya)
        # A chef that is not in this order cannot be picked.
        other = self.client.get(f"/api/orders/{oid}/whatsapp?chef=someone@else.in").get_json()["link"]
        self.assertTrue("wa.me/919000000001" in other or "wa.me/919000000002" in other)

    def test_admin_session_cannot_use_cart_checkout_or_order(self) -> None:
        self._login("admin", "admin@emeraldheights.in", "Admin@123")
        before = self.dbm.collection("orders").count_documents({})
        for body in (
            {"action": "update_cart", "cart": [{"id": 101, "qty": 1}]},
            {"action": "place_order", "cart": [{"id": 101, "qty": 1}], "order": {"paymentMethod": "COD"}},
            {"action": "activate_subscription", "plan": {"id": 1}},
        ):
            res = self.client.post("/api/sync", json=body)
            self.assertEqual(res.status_code, 403, (body["action"], res.get_json()))
            self.assertIn("Admins cannot", res.get_json()["error"])
        self.assertEqual(self.dbm.collection("orders").count_documents({}), before)
        self.assertIsNone(self.dbm.collection("cart").find_one({"user_email": "admin@emeraldheights.in", "items.0": {"$exists": True}}))
        # Chefs and riders are refused too; customers still order as before.
        for role, email, pw in (("chef", "priya.chef@emeraldheights.in", "chef123"), ("delivery", "arun.delivery@emeraldheights.in", "delivery123")):
            self.client.post("/api/auth/logout")
            self._login(role, email, pw)
            self.assertEqual(self._order(qty=1).status_code, 403)
            self.assertEqual(self.client.post("/api/sync", json={"action": "update_cart", "cart": []}).status_code, 403)
        self.client.post("/api/auth/logout")
        self._customer()
        self.assertEqual(self._order(qty=1).status_code, 201)

    def test_admin_lands_on_console_header_and_preview(self) -> None:
        page = self._page()
        sync = self._sync_js()
        # Login and reload both go to each role's own home; admin = console Overview.
        self.assertEqual(sync.count("openRoleHome();"), 3)
        self.assertNotIn('if (loggedInRole === "customer") navigateCustomerPage("menu");\n        else switchModule(loggedInRole);', sync)
        self.assertIn('switchModule("admin");\n        setAdminSection("overview");', page)
        # Never into the resident portal by accident (admin outside preview, chef, rider).
        self.assertIn('if (["chef", "delivery"].includes(loggedInRole) || (loggedInRole === "admin" && !adminPreviewMode)) {', page)
        self.assertIn('if (loggedInRole === "admin" && mod === "customer" && !adminPreviewMode) mod = "admin";', page)
        # Cart / wallet / resident links only for customers.
        self.assertIn('if (navCartBtn) navCartBtn.classList.toggle("d-none", loggedInRole !== "customer");', sync)
        self.assertIn('if (custNavLinks) custNavLinks.classList.toggle("d-none", loggedInRole !== "customer");', sync)
        # Admin header links, each calling setAdminSection.
        header = page[page.index('id="adminTopNavLinks"'):page.index("</div>", page.index('id="adminTopNavLinks"'))]
        self.assertEqual(re.findall(r'onclick="adminNavGo\(\'([a-z]+)\'\)">([^<]+)</button>', header),
                         [("overview", "Overview"), ("orders", "Orders"), ("chefs", "Home Chefs"), ("customers", "Customers"), ("revenue", "Revenue")])
        self.assertIn("function adminNavGo(sec) {\n      if (adminPreviewMode) endAdminPreviewChrome();\n      switchModule(\"admin\");\n      setAdminSection(sec);", page)
        self.assertIn('if (flatEl) flatEl.textContent = `RWA Office · ${u.flat_no || "Admin"}`;', page)
        # Preview: yellow bar, Exit preview, ordering buttons disabled, blocked pages.
        self.assertIn("You're previewing the resident site as admin. Ordering is disabled.", page)
        self.assertIn('onclick="exitAdminPreview()">Exit preview</button>', page)
        self.assertIn('var ADMIN_PREVIEW_BLOCKED_PAGES = ["cart", "checkout", "success", "orders", "tracking", "profile"];', page)
        self.assertIn("el.disabled = true;", page)
        # The admin's own login still works and names the real account.
        res = self._login("admin", "admin@emeraldheights.in", "Admin@123").get_json()["user"]
        self.assertEqual((res["name"], res["role"]), ("Emerald Heights Admin", "admin"))

    def test_add_to_cart_stays_on_page_and_order_now_opens_checkout(self) -> None:
        page = self._page()
        add = page[page.index("    function addToCartOnly(id) {"):page.index("    function addToCartAndGoCheckout(id) {")]
        self.assertNotIn("navigateCustomerPage", add)  # Add keeps you on the page and scroll position
        self.assertIn("if (!lockCartDish(d.id)) return;", add)  # no double-add while syncing
        self.assertIn("showCartToast(d);", add)
        order_now = page[page.index("    function addToCartAndGoCheckout(id) {"):page.index("    function detailsOrderNow(id) {")]
        self.assertIn("if (!getCartQtyForDish(d.id)) {", order_now)
        self.assertIn("proceedToCheckoutPage();", order_now)
        self.assertNotIn("navigateCustomerPage(\"cart\")", order_now)
        self.assertIn('onclick="detailsOrderNow(${d.id})">Order Now &rarr;</button>', page)
        self.assertNotIn("addDetailedDishToCart(${d.id}); navigateCustomerPage('cart');", page)
        # Every customer Add is the shared control (cards, healthy cards, modal, dish page).
        self.assertGreaterEqual(page.count("cartControlHtml(d)"), 3)
        self.assertIn('${cartControlHtml(d, "lg")}', page)
        self.assertIn('if (soldOut) return `<span class="gck-soldout">Sold out today</span>`;', page)
        self.assertIn("const atMax = !d.acceptPreorder && inCart >= stock;", page)
        self.assertIn("if (delta < 0 && qty <= 1) window.removeFromCart(id);\n      else window.changeCartQty(id, delta);", page)
        self.assertIn('<span class="gck-stock-hint">Only ${stock} left</span>', page)
        # Badge bump, bottom bar (hidden on cart/checkout), one toast with Undo.
        self.assertIn('navCountEl.classList.add("gck-badge-bump");', page)
        self.assertIn('!["cart", "checkout", "success"].includes(activeCustomerPage)', page)
        self.assertIn('onclick="undoCartAdd(${d.id})">Undo</button>', page)
        self.assertIn('let el = document.getElementById("gckCartToast");', page)
        # The server cart survives a reload: bootstrap returns what update_cart stored.
        self._customer()
        self.assertEqual(self.client.post("/api/sync", json={"action": "update_cart", "cart": [{"id": 101, "qty": 2}]}).status_code, 200)
        boot = self.client.get("/api/bootstrap").get_json()
        self.assertEqual([(c["id"], c["qty"]) for c in boot["cart"]], [(101, 2)])

    def test_food_waste_and_subscriptions_explain_empty_state(self) -> None:
        page = self._page()
        # No batches: "—" with a note, never 100% and never a divide by zero.
        self.assertIn('id="wasteStatEfficiency">&mdash;</div><div class="small text-muted" id="wasteStatEfficiencyNote">No batches logged yet</div>', page)
        self.assertIn('setEl("wasteStatEfficiency", hasBatches ? `${effPct}%` : "—");', page)
        self.assertIn('setEl("wasteStatEfficiencyNote", hasBatches ? "Zero-waste target" : "No batches logged yet");', page)
        # Unpriced plans explain themselves; priced plans get a working Subscribe button.
        self.assertNotIn("Awaiting Admin Price", page)
        self.assertIn("Plans open once the RWA office sets prices.", page)
        self.assertIn("onclick=\"startChefSubCheckout('${p.package_id}')\">${isCur ? \"Renew / Extend Package\" : \"Subscribe\"}</button>", page)

    def test_menu_has_one_search_plain_sections_and_short_sidebar(self) -> None:
        page = self._page()
        # One search on the Food Menu; the Healthy box and the Smart Search page are gone.
        self.assertEqual(page.count('id="menuSearchInput"'), 1)
        for gone in ('id="healthySearchInput"', 'id="smartSearchInput"', 'id="page-cust-search"', "custSideBtn-search"):
            self.assertNotIn(gone, page)
        # Icon sits inside the field, on its left (not a separate flex item above the input on phones).
        field = page[page.index('<div class="gck-search-field">'):page.index('id="menuSearchClearBtn"')]
        self.assertLess(field.index("bi-search gck-search-ico"), field.index('id="menuSearchInput"'))
        self.assertIn('oninput="onMenuSearchInput()"', field)
        self.assertNotIn(".nc-search-card { flex-direction: column", page)
        self.assertIn("_menuSearchTimer = setTimeout(renderCustomerMenu, 200);", page)  # debounced
        self.assertIn('onclick="clearMenuSearch()">Clear</button>', page)
        self.assertNotIn("AI Filter", page)
        self.assertNotIn("triggerSmartAiSearch", page)
        self.assertIn("executeFoodSearch('Biryani')", page[page.index('id="menuSearchChips"'):])
        # Every section uses the same matcher, and old search links open the menu with the search focused.
        self.assertGreaterEqual(page.count("dishMatchesMenuSearch(d, q)"), 3)
        execute = page[page.index("    function executeFoodSearch(queryText) {"):page.index("    function focusMenuSearch() {")]
        self.assertIn('navigateCustomerPage("menu");', execute)
        self.assertIn("focusMenuSearch();", execute)
        self.assertIn('const focusSearch = pageName === "search";', page)
        # Plain section titles: no CATEGORY eyebrows and no "Normal Foods" wording on the page.
        for gone in ("CATEGORY 1", "CATEGORY 2", "CATEGORY 3", "All Normal Foods", "Normal Foods &rarr;", "No Normal Foods match"):
            self.assertNotIn(gone, page)
        self.assertIn('<h3 class="fw-bold mb-1" style="color:#1B1F1A;">Healthy</h3>', page)
        self.assertIn('<h3 class="fw-bold mb-1" style="color:#1B1F1A;">Drinks</h3>', page)
        # Sidebar keeps only the account pages; Food Menu, Healthy Food and Festival Offers live in the header.
        for gone in ('id="custSideBtn-menu"', 'id="custSideBtn-healthy"', 'id="custSideBtn-offers"'):
            self.assertNotIn(gone, page)
        for kept in ('id="custSideBtn-cart"', 'id="custSideBtn-orders"', 'id="custSideBtn-tracking"', 'id="custSideBtn-profile"'):
            self.assertIn(kept, page)
        # The festival banner only shows an offer whose dates include today.
        self.assertIn("return s <= today && today <= e;", page)
        self.assertIn("const live = liveFestivalPromos();", page)

    def test_opening_the_bell_marks_notifications_read_per_user(self) -> None:
        from app import _mark_notifications_read, _user_notifications
        notes = self.dbm.collection("notifications")
        notes.insert_one({"id": "N-own", "recipient_email": "ananya@emeraldheights.in", "role": "customer",
                          "title": "Own", "message": "m", "read": False, "created_at": "2026-12-01T10:00:00"})
        notes.insert_one({"id": "N-all", "recipient_email": "", "role": "customer",
                          "title": "Broadcast", "message": "m", "read": False, "created_at": "2026-12-01T11:00:00"})
        self._customer()
        unread = lambda: [n.get("id") for n in self.client.get("/api/bootstrap").get_json()["notifications"] if not n.get("read")]
        self.assertTrue({"N-own", "N-all"} <= set(unread()))
        res = self.client.post("/api/sync", json={"action": "mark_notifications_read"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["unread"], 0)
        self.assertEqual(unread(), [])  # bell badge hides at 0, and stays at 0 after a reload
        listed = self.client.get("/api/notifications").get_json()["notifications"]
        self.assertTrue(all(n["read"] for n in listed))
        self.assertTrue(all("read_by" not in n for n in listed))  # other readers' emails are never sent
        # A broadcast read by Ananya is still unread for every other resident.
        other = {"email": "kavya@emeraldheights.in", "role": "customer"}
        self.assertFalse(next(n for n in _user_notifications(self.dbm, other) if n.get("id") == "N-all")["read"])
        self.assertGreaterEqual(_mark_notifications_read(self.dbm, other), 1)
        self.assertTrue(next(n for n in _user_notifications(self.dbm, other) if n.get("id") == "N-all")["read"])
        # The page clears the badge as soon as the bell panel opens, and tells the server.
        page = self._page()
        self.assertIn('document.addEventListener("shown.bs.modal", e => { if (e.target && e.target.id === "notificationsModal") markShownNotificationsRead(); });', page)
        sync = (Path(__file__).parent / "static" / "backend_sync.js").read_text(encoding="utf-8")
        self.assertIn("window.syncNotificationsRead = async function () {", sync)


if __name__ == "__main__":
    unittest.main()
