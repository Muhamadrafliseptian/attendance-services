"""
Melihat dan mengelola pengguna di mesin ZKTeco, dipakai aplikasi eabsensi.

Beda dengan /set-user dan /delete-user di zk_service.py:
- mengubah nama tidak menghapus PIN, kartu, grup, atau hak admin yang sudah ada
- nomor slot (uid) dicari di sini, jadi pengguna lain tidak tertimpa
- hasil tulisan dibaca ulang dari mesin sebelum dilaporkan berhasil
"""
from collections import Counter
from contextlib import contextmanager
from itertools import chain
from struct import unpack
from threading import Lock
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from zk import ZK, const
from zk.user import User

from zk_service import verify_api_key

router = APIRouter(prefix="/machine", dependencies=[Depends(verify_api_key)])

MAX_UID = 32767  # perintah hapus di pyzk memakai bilangan 16 bit bertanda
_locks = {}
_locks_guard = Lock()


class Machine(BaseModel):
    ip: str
    port: int = 4370


class NewUser(BaseModel):
    user_id: str
    name: str
    card: int = 0
    admin: bool = False


class AddUsers(Machine):
    users: List[NewUser]
    shorten: bool = False  # potong nama yang terlalu panjang, bukan menolaknya


class EditUser(Machine):
    uid: int
    user_id: str
    name: Optional[str] = None
    card: Optional[int] = None
    admin: Optional[bool] = None


class DeleteUser(Machine):
    uid: int
    user_id: str


def refuse(message):
    """409: permintaan ditolak dengan alasan yang boleh ditampilkan ke pengguna."""
    raise HTTPException(status_code=409, detail=message)


@contextmanager
def machine(m, timeout=20):
    """Satu mesin hanya dipakai satu permintaan dalam satu waktu."""
    with _locks_guard:
        lock = _locks.setdefault(m.ip, Lock())
    if not lock.acquire(timeout=60):
        refuse("Mesin sedang dipakai proses lain, coba lagi sebentar lagi")
    conn = None
    try:
        conn = ZK(m.ip, port=m.port, timeout=timeout, password=0, ommit_ping=True).connect()
        yield conn
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        try:
            if conn:
                conn.disconnect()
        except Exception:
            pass
        lock.release()


def safe(fn):
    try:
        return fn()
    except Exception:
        return None


def read_users(conn):
    """Daftar pengguna, hanya kalau terbaca utuh. Daftar yang terpotong bisa membuat slot orang lain tertimpa."""
    users = conn.get_users()
    if len(users) != conn.users:
        raise RuntimeError("Daftar pengguna terbaca %d dari %d" % (len(users), conn.users))
    return users


def is_admin(user):
    return user.privilege == const.USER_ADMIN


def check_name(conn, name, shorten=False):
    name = " ".join(name.split())
    size = len(name.encode(conn.encoding, errors="ignore"))
    limit = 8 if conn.user_packet_size == 28 else 24
    if not name:
        refuse("Nama tidak boleh kosong")
    if size > limit and shorten:
        return name.encode(conn.encoding, errors="ignore")[:limit].decode(conn.encoding, errors="ignore").strip()
    if size > limit:
        refuse("Nama \"%s\" terlalu panjang, mesin ini hanya muat %d huruf" % (name, limit))
    return name


def check_card(users, card, user_id):
    if not 0 <= card <= 4294967295:
        refuse("Nomor kartu tidak valid")
    owner = next((u for u in users if card and u.card == card and u.user_id != user_id), None)
    if owner:
        refuse("Kartu %s sudah dipakai %s (ID %s)" % (card, owner.name, owner.user_id))


def find(users, uid, user_id):
    user = next((u for u in users if u.user_id == user_id), None)
    if not user or user.uid != uid:
        refuse("Pengguna ID %s sudah berubah atau tidak ada lagi di mesin, muat ulang daftarnya" % user_id)
    return user


def keep_one_admin(users, user):
    if is_admin(user) and sum(1 for u in users if is_admin(u)) <= 1:
        refuse("%s satu-satunya admin di mesin ini. Tanpa admin, menu mesin bisa dibuka siapa saja. Jadikan orang lain admin dulu" % user.name)


def logs_by_slot(conn):
    """Mesin lama mencatat absen 8 byte per baris, hanya berisi nomor slot tanpa ID pengguna."""
    if conn.user_packet_size != 28 or not conn.records:
        return False
    data, size = conn.read_with_buffer(const.CMD_ATTLOG_RRQ)
    return size >= 4 and unpack("<I", data[:4])[0] // conn.records == 8


def output(user, fingers=None):
    return {
        "uid": user.uid,
        "user_id": str(user.user_id),
        # pyzk mengisi "NN-..." kalau nama di mesin kosong
        "name": "" if user.name == "NN-%s" % user.user_id else user.name,
        "admin": is_admin(user),
        "privilege": user.privilege,
        "card": user.card,
        "has_password": bool(user.password),
        "fingers": None if fingers is None else fingers.get(user.uid, 0),
    }


@router.post("/detail")
def detail(m: Machine):
    with machine(m) as conn:
        users = read_users(conn)
        now = safe(conn.get_time)
        info = {
            "device_name": safe(conn.get_device_name),
            "serial_number": safe(conn.get_serialnumber),
            "firmware_version": safe(conn.get_firmware_version),
            "platform": safe(conn.get_platform),
            "mac_address": safe(conn.get_mac),
            "device_time": now.strftime("%Y-%m-%d %H:%M:%S") if now else None,
            "name_limit": 8 if conn.user_packet_size == 28 else 24,
            "users": conn.users, "users_cap": conn.users_cap,
            "fingers": conn.fingers, "fingers_cap": conn.fingers_cap,
            "faces": conn.faces, "faces_cap": conn.faces_cap,
            "records": conn.records, "records_cap": conn.rec_cap,
        }
        # Hanya jumlah jari yang dikirim, data sidik jarinya tidak keluar dari sini
        templates = safe(conn.get_templates)
        fingers = None if templates is None else Counter(t.uid for t in templates)
        return {"success": True, "info": info, "users": [output(u, fingers) for u in users]}


@router.post("/users-add")
def users_add(m: AddUsers):
    with machine(m) as conn:
        users = read_users(conn)
        taken = {u.uid for u in users}
        known = {u.user_id: u for u in users}
        # Slot kosong bekas orang lain dipakai paling akhir: mesin lama mencatat absen per slot,
        # jadi absen pemilik lama bisa ikut terbaca sebagai milik orang baru
        top = max(taken, default=0)
        free = (i for i in chain(range(top + 1, MAX_UID + 1), range(1, top)) if i not in taken)
        # Ikuti grup yang sudah dipakai pengguna lain di mesin ini
        groups = Counter(u.group_id for u in users)
        group = groups.most_common(1)[0][0] if groups else ""
        room = conn.users_cap - len(users) if conn.users_cap else None
        added, failed = [], []
        for new in m.users:
            try:
                if not new.user_id.isdigit() or len(new.user_id) > 9 or int(new.user_id) == 0:
                    refuse("ID harus angka, paling banyak 9 digit")
                if new.user_id in known:
                    refuse("ID %s sudah dipakai %s di mesin ini" % (new.user_id, known[new.user_id].name))
                if room is not None and room <= 0:
                    refuse("Mesin sudah penuh (%d pengguna)" % conn.users_cap)
                name = check_name(conn, new.name, m.shorten)
                check_card(known.values(), new.card, new.user_id)
            except HTTPException as e:
                failed.append({"user_id": new.user_id, "message": e.detail})
                continue
            uid = next(free, None)
            if uid is None:
                failed.append({"user_id": new.user_id, "message": "Mesin sudah penuh"})
                continue
            try:
                conn.set_user(uid=uid, name=name, privilege=const.USER_ADMIN if new.admin else const.USER_DEFAULT,
                              password="", group_id=group, user_id=new.user_id, card=new.card)
            except Exception as e:
                failed.append({"user_id": new.user_id, "message": "Mesin menolak menyimpan (%s)" % e})
                continue
            added.append(new.user_id)
            known[new.user_id] = User(uid, name, const.USER_DEFAULT, "", group, new.user_id, new.card)
            if room is not None:
                room -= 1

        after = {u.user_id: u for u in read_users(conn)} if added else {}
        for user_id in [i for i in added if i not in after]:
            added.remove(user_id)
            failed.append({"user_id": user_id, "message": "Tidak tersimpan di mesin"})
        return {"success": True, "added": added, "failed": failed}


@router.post("/user-edit")
def user_edit(m: EditUser):
    with machine(m) as conn:
        users = read_users(conn)
        user = find(users, m.uid, m.user_id)
        if user.privilege not in (const.USER_DEFAULT, const.USER_ADMIN) and m.admin is None:
            refuse("%s punya hak khusus di mesin, ubah langsung dari mesinnya" % user.name)
        privilege = user.privilege if m.admin is None else (const.USER_ADMIN if m.admin else const.USER_DEFAULT)
        if privilege != const.USER_ADMIN:
            keep_one_admin(users, user)
        name = user.name if m.name is None else check_name(conn, m.name)
        card = user.card if m.card is None else m.card
        check_card(users, card, user.user_id)
        conn.set_user(uid=user.uid, name=name, privilege=privilege, password=user.password,
                      group_id=user.group_id, user_id=user.user_id, card=card)
        saved = next((u for u in read_users(conn) if u.user_id == user.user_id), None)
        if not saved or (saved.name, saved.privilege, saved.card) != (name, privilege, card):
            refuse("Mesin tidak menyimpan semua perubahan, cek lagi datanya")
        return {"success": True, "user": output(saved)}


@router.post("/user-delete")
def user_delete(m: DeleteUser):
    with machine(m) as conn:
        users = read_users(conn)
        user = find(users, m.uid, m.user_id)
        keep_one_admin(users, user)
        if logs_by_slot(conn):
            refuse("Mesin tipe ini mencatat absen per nomor slot. Kalau %s dihapus, absen lamanya bisa terbaca sebagai milik orang lain. Cukup nonaktifkan di Data pegawai" % user.name)
        conn.delete_user(uid=user.uid)
        if any(u.user_id == user.user_id for u in read_users(conn)):
            refuse("Mesin tidak menghapus pengguna ini, coba lagi")
        return {"success": True}
