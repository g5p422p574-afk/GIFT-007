from datetime import datetime, timedelta
import csv
import io
import re
from flask import Blueprint, render_template, request, redirect, url_for, current_app, session, abort, flash, Response
from sqlalchemy import Integer, cast, func, text as _sql_text
from sqlalchemy.orm import joinedload
from models import db, Product, User, Store, Order, OrderItem
from image_utils import save_upload
from security import audit, get_real_ip
from cart_rules import MIXED_DELIVERY_MESSAGE, has_mixed_delivery

orders_bp = Blueprint("orders", __name__)


def _cst_datetime_expression(column):
    """Return a database expression converting a UTC datetime to Beijing time."""
    database_uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if database_uri.startswith("sqlite"):
        return func.datetime(column, "+8 hours")
    return column + _sql_text("INTERVAL 8 HOUR")


def _cst_hhmmss_expression(column):
    """Return Beijing local time as an HHMMSS integer for exact boundaries."""
    database_uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if database_uri.startswith("sqlite"):
        return cast(func.strftime("%H%M%S", column, "+8 hours"), Integer)
    cst_datetime = _cst_datetime_expression(column)
    return (
        func.hour(cst_datetime) * 10000
        + func.minute(cst_datetime) * 100
        + func.second(cst_datetime)
    )


def _shelf_sort_key(item):
    """Sort shelf numbers naturally so A2 comes before A10."""
    shelf_no = (item.display_shelf_no or "").strip().casefold()
    natural_parts = tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in re.split(r"(\d+)", shelf_no)
    )
    return natural_parts, item.id or 0


def _items_by_shelf(items):
    return sorted(items, key=_shelf_sort_key)


def _deny(order, reason="store_id mismatch"):
    """Log an unauthorized access attempt and abort with 404."""
    ip = get_real_ip()
    ua = request.headers.get("User-Agent", "")
    uid = session.get("user_id")
    audit.log("unauthorized_access", ip=ip, user_agent=ua, user_id=uid,
              detail=f"order_id={order.id} {reason}")
    audit.log("order_404", ip=ip, user_agent=ua, user_id=uid,
              detail=f"order_id={order.id}")
    abort(404)


def is_admin_user():
    return session.get("is_admin", False)


def get_session_user():
    if "user_id" in session:
        return User.query.get(session["user_id"])
    if "admin_id" in session:
        return User.query.get(session["admin_id"])
    return None


def _filtered_orders_query():
    """Build the order-list query and return its normalized filter values."""
    q = request.args.get("q", "").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    time_period = request.args.get("time_period", "").strip()
    if time_period not in ("early", "late"):
        time_period = ""

    orders = Order.query
    # Non-admin users see only their current store's orders.
    if not is_admin_user():
        if "user_id" not in session or "store_id" not in session:
            orders = orders.filter(Order.id == 0)
        else:
            orders = orders.filter(Order.store_id == session["store_id"])

    if q:
        filters = (
            Order.customer_name.contains(q)
            | Order.customer_address.contains(q)
            | Order.tracking_no.contains(q)
            | Order.items.any(OrderItem.product.has(name=q))
            | Order.items.any(OrderItem.product_name.contains(q))
        )
        if is_admin_user():
            filters = filters | Order.store.has(Store.store_name.contains(q))
        orders = orders.filter(filters)
    if date_from:
        # Start of the selected Beijing date, converted to UTC.
        utc_from = datetime.strptime(date_from, "%Y-%m-%d") - timedelta(hours=8)
        orders = orders.filter(Order.created_at >= utc_from)
    if date_to:
        # End of the selected Beijing date, converted to UTC.
        utc_to = datetime.strptime(date_to, "%Y-%m-%d").replace(
            hour=23, minute=59, second=59
        ) - timedelta(hours=8)
        orders = orders.filter(Order.created_at <= utc_to)
    if time_period:
        cst_hhmmss = _cst_hhmmss_expression(Order.created_at)
        if time_period == "early":
            orders = orders.filter(cst_hhmmss <= 80000)
        else:
            orders = orders.filter(cst_hhmmss >= 120000)

    return orders, q, date_from, date_to, time_period


def _csv_text(value):
    """Protect user-controlled CSV cells from spreadsheet formula execution."""
    value = "" if value is None else str(value)
    if value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


@orders_bp.route("/")
def list_orders():
    orders, q, date_from, date_to, time_period = _filtered_orders_query()

    # Pagination
    page = request.args.get("page", 1, type=int)
    per_page = request.args.get("per_page", 20, type=int)
    if per_page not in (20, 50, 100):
        per_page = 20
    pagination = orders.options(
        joinedload(Order.items).joinedload(OrderItem.product)
    ).order_by(Order.created_at.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )
    orders = pagination.items

    # Admin viewing orders: mark current page unviewed as viewed
    if is_admin_user():
        unviewed = [o for o in orders if not o.is_viewed]
        if unviewed:
            for o in unviewed:
                o.is_viewed = True
            db.session.commit()

    # Build base URL for pagination (all params except page & per_page)
    page_args = {k: v for k, v in request.args.items() if k not in ("page", "per_page")}
    page_url_from = request.args.get("page", "")
    # Construct query string manually for the template
    qs_parts = []
    for k, v in page_args.items():
        qs_parts.append(f"{k}={v}")
    page_url = request.path + "?" + ("&".join(qs_parts) + "&" if qs_parts else "")
    per_page_val = per_page

    return render_template("order_list.html", orders=orders, pagination=pagination,
                           q=q, date_from=date_from, date_to=date_to,
                           time_period=time_period,
                           is_admin=is_admin_user(), session_user=get_session_user(),
                           page_url=page_url, per_page=per_page_val)


@orders_bp.route("/export")
def export_orders():
    """Export every admin-visible order matching the current list filters."""
    if not is_admin_user():
        return redirect(url_for("home.admin_login"))

    orders, _, _, _, _ = _filtered_orders_query()
    rows = orders.options(
        joinedload(Order.store),
        joinedload(Order.items).joinedload(OrderItem.product),
    ).order_by(Order.created_at.desc()).all()

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "订单号", "下单时间", "店名", "客户", "联系电话", "商品明细",
        "商品数量", "金额", "收货地址", "状态", "快递单号",
    ])
    status_labels = {
        "ordered": "已下单",
        "confirmed": "已确认",
        "shipped": "已发货",
        "canceled": "已取消",
    }
    for order in rows:
        item_details = "；".join(
            f"{item.display_name} × {item.quantity}"
            for item in order.items
        )
        item_count = sum(item.quantity for item in order.items)
        created_cst = order.created_at + timedelta(hours=8)
        writer.writerow([
            order.id,
            created_cst.strftime("%Y-%m-%d %H:%M:%S"),
            _csv_text(order.store.store_name if order.store else "-"),
            _csv_text(order.customer_name),
            _csv_text(order.customer_phone),
            _csv_text(item_details),
            item_count,
            f"{order.total_amount:.2f}",
            _csv_text(order.customer_address),
            status_labels.get(order.status, order.status),
            _csv_text(order.tracking_no),
        ])

    filename = datetime.now().strftime("orders_%Y%m%d_%H%M%S.csv")
    return Response(
        output.getvalue().encode("utf-8-sig"),
        content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@orders_bp.route("/<int:order_id>")
def detail(order_id):
    order = Order.query.options(
        joinedload(Order.items).joinedload(OrderItem.product)
    ).get_or_404(order_id)
    # Non-admin users can only view their own store's orders
    if not is_admin_user():
        if "user_id" not in session or "store_id" not in session:
            return redirect(url_for("home.login"))
        if order.store_id != session["store_id"]:
            _deny(order)
    if is_admin_user() and not order.is_viewed:
        order.is_viewed = True
        db.session.commit()
    is_admin = is_admin_user()
    return render_template("order_detail.html", order=order, is_admin=is_admin, session_user=get_session_user())


@orders_bp.route("/<int:order_id>/confirm", methods=["POST"])
def confirm_order(order_id):
    if not is_admin_user():
        return redirect(url_for("home.login"))
    order = Order.query.get_or_404(order_id)
    if order.status == "ordered":
        order.status = "confirmed"
        db.session.commit()
    return redirect(request.referrer or url_for("orders.list_orders", admin=1))


@orders_bp.route("/<int:order_id>/ship", methods=["POST"])
def ship(order_id):
    if not is_admin_user():
        return redirect(url_for("home.login"))
    order = Order.query.get_or_404(order_id)
    tracking_no = request.form.get("tracking_no", "").strip()
    shipping_image = save_upload(
        request.files.get("shipping_image"), current_app.config["UPLOAD_FOLDER"]
    )

    if tracking_no:
        order.tracking_no = tracking_no
    if shipping_image:
        order.shipping_image = shipping_image
    if tracking_no or shipping_image:
        order.status = "shipped"

    db.session.commit()
    return redirect(url_for("orders.detail", order_id=order.id, admin=1))


@orders_bp.route("/<int:order_id>/tracking/update", methods=["POST"])
def update_tracking(order_id):
    """Allow administrators to correct or add a shipment tracking number."""
    if not is_admin_user():
        return redirect(url_for("home.login"))

    order = Order.query.get_or_404(order_id)
    tracking_no = request.form.get("tracking_no", "").strip()
    if not tracking_no:
        flash("快递单号不能为空", "error")
    elif len(tracking_no) > 100:
        flash("快递单号不能超过100个字符", "error")
    elif tracking_no == order.tracking_no:
        flash("快递单号未发生变化", "success")
    else:
        old_tracking_no = order.tracking_no
        order.tracking_no = tracking_no
        db.session.commit()
        audit.log(
            "tracking_number_updated",
            ip=get_real_ip(),
            user_agent=request.headers.get("User-Agent", ""),
            user_id=session.get("admin_id"),
            detail=(
                f"order_id={order.id} old={old_tracking_no or '-'} "
                f"new={tracking_no}"
            ),
        )
        flash("快递单号已更新", "success")

    return redirect(url_for("orders.detail", order_id=order.id, admin=1))


@orders_bp.route("/<int:order_id>/payment/update", methods=["POST"])
def update_payment(order_id):
    if "user_id" not in session or "store_id" not in session:
        return redirect(url_for("home.login"))
    order = Order.query.get_or_404(order_id)
    if order.store_id != session["store_id"]:
        _deny(order)
    if order.status not in ("ordered", "confirmed"):
        return redirect(url_for("orders.detail", order_id=order.id))
    new_image = save_upload(
        request.files.get("payment_image"), current_app.config["UPLOAD_FOLDER"]
    )
    if new_image:
        order.payment_image = new_image
        db.session.commit()
    return redirect(url_for("orders.detail", order_id=order.id))


@orders_bp.route("/<int:order_id>/cancel", methods=["POST"])
def cancel_order(order_id):
    if "user_id" not in session or "store_id" not in session:
        return redirect(url_for("home.login"))
    order = Order.query.get_or_404(order_id)
    if order.store_id != session["store_id"]:
        _deny(order)
    if order.status == "ordered" and order.inventory_deducted:
        # Return inventory for stock-managed products. Lock rows to avoid
        # racing with another checkout or stock edit.
        item_quantities = {item.product_id: item.quantity for item in order.items}
        products = (
            Product.query.filter(Product.id.in_(sorted(item_quantities)))
            .order_by(Product.id)
            .with_for_update()
            .all()
        )
        for product in products:
            if product.stock is not None:
                product.stock += item_quantities[product.id]
        order.inventory_deducted = False
        order.status = "canceled"
        db.session.commit()
    elif order.status == "ordered":
        order.status = "canceled"
        db.session.commit()
    return redirect(url_for("orders.detail", order_id=order.id))


@orders_bp.route("/<int:order_id>/reorder", methods=["POST"])
def reorder(order_id):
    """Copy an order's product quantities into the current store's cart."""
    if "user_id" not in session or "store_id" not in session:
        return redirect(url_for("home.login"))

    order = Order.query.options(joinedload(Order.items)).get_or_404(order_id)
    if order.store_id != session["store_id"]:
        _deny(order)

    quantities = {}
    for item in order.items:
        quantities[item.product_id] = quantities.get(item.product_id, 0) + item.quantity

    cart = session.get("cart", {})
    product_ids = set(quantities)
    product_ids.update(
        int(product_id) for product_id in cart
        if str(product_id).isdigit()
    )
    products = Product.query.filter(
        Product.id.in_(product_ids), Product.is_deleted.is_(False)
    ).all() if product_ids else []
    if has_mixed_delivery(products):
        flash(MIXED_DELIVERY_MESSAGE, "error")
        return redirect(url_for("home.cart"))
    available_product_ids = {product.id for product in products}
    unavailable_count = 0
    for product_id, quantity in quantities.items():
        if product_id not in available_product_ids:
            unavailable_count += 1
            continue
        # Preserve unrelated cart items, but make reordered products match the
        # original order exactly instead of accumulating duplicate quantities.
        cart[str(product_id)] = quantity
    session["cart"] = cart
    if unavailable_count:
        flash(f"原订单中有 {unavailable_count} 种商品已下架，未加入购物车", "error")

    return redirect(url_for("home.cart"))


@orders_bp.route("/<int:order_id>/print")
def print_order(order_id):
    order = Order.query.get_or_404(order_id)
    # Only admin or the store that owns the order can print
    if not is_admin_user():
        if "user_id" not in session or "store_id" not in session:
            return redirect(url_for("home.login"))
        if order.store_id != session["store_id"]:
            _deny(order)
    return render_template(
        "order_print.html", order=order, sorted_items=_items_by_shelf(order.items)
    )


@orders_bp.route("/batch-print")
def batch_print():
    if not is_admin_user():
        return redirect(url_for("home.login"))
    ids = request.args.get("ids", "")
    if not ids:
        return redirect(url_for("orders.list_orders"))
    id_list = [int(i) for i in ids.split(",") if i.strip().isdigit()]
    orders = Order.query.options(
        joinedload(Order.items).joinedload(OrderItem.product)
    ).filter(Order.id.in_(id_list)).order_by(Order.created_at.desc()).all()
    sorted_items_by_order = {
        order.id: _items_by_shelf(order.items) for order in orders
    }
    return render_template(
        "order_batch_print.html",
        orders=orders,
        sorted_items_by_order=sorted_items_by_order,
    )


@orders_bp.route("/after-sales")
def my_after_sales():
    if "user_id" not in session or "store_id" not in session:
        return redirect(url_for("home.login"))
    orders = Order.query.options(
        joinedload(Order.items).joinedload(OrderItem.product)
    ).filter(
        Order.store_id == session["store_id"],
        Order.after_sale_status.in_(["pending", "processing", "done"])
    ).order_by(Order.after_sale_created_at.desc()).all()
    return render_template("client_after_sales.html", orders=orders, session_user=get_session_user())


@orders_bp.route("/<int:order_id>/after-sale", methods=["POST"])
def request_after_sale(order_id):
    if "user_id" not in session or "store_id" not in session:
        return redirect(url_for("home.login"))
    order = Order.query.get_or_404(order_id)
    # Only allow client's own store's orders
    if order.store_id != session["store_id"]:
        _deny(order)
    # Only allow if order is shipped and no existing after-sale
    if order.status == "shipped" and not order.after_sale_status:
        order.after_sale_status = "pending"
        order.after_sale_reason = request.form.get("reason", "").strip()
        order.after_sale_created_at = datetime.utcnow()
        db.session.commit()
    return redirect(url_for("orders.detail", order_id=order.id))
