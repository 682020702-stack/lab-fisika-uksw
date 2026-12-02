import re
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.auth import get_admin_user, get_current_user
from backend.database import get_db
from backend.models import Barang, DetailPeminjaman, Notifikasi, Peminjaman, User
from backend.receipts import build_loan_receipt
from backend.schemas import PeminjamanCreate, PeminjamanResponse, PeminjamanReturn
from backend.utils import log_aktivitas

router = APIRouter(prefix="/peminjaman", tags=["Peminjaman"])


def _generate_kode_peminjaman(db: Session, tanggal_pinjam: datetime) -> str:
    date_prefix = f"PJM-{tanggal_pinjam:%Y%m%d}-"
    existing_codes = (
        db.query(Peminjaman.kode_peminjaman)
        .filter(Peminjaman.kode_peminjaman.like(f"{date_prefix}%"))
        .all()
    )
    sequences = (
        int(match.group(1))
        for (code,) in existing_codes
        if (match := re.fullmatch(r"PJM-\d{8}-(\d+)", code))
    )
    next_sequence = max(sequences, default=0) + 1
    return f"{date_prefix}{next_sequence:04d}"


def _buat_notifikasi(db: Session, user_id: int, pesan: str) -> None:
    db.add(Notifikasi(user_id=user_id, pesan=pesan))


def _get_peminjaman(db: Session, peminjaman_id: int) -> Peminjaman:
    peminjaman = db.get(Peminjaman, peminjaman_id)
    if peminjaman is None:
        raise HTTPException(status_code=404, detail="Transaksi tidak ditemukan")
    return peminjaman


def _transisikan_status(
    db: Session,
    peminjaman: Peminjaman,
    status_asal: str,
    status_tujuan: str,
) -> None:
    # FLOWCHART UPDATE: hanya izinkan status asal yang diharapkan.
    if peminjaman.status != status_asal:
        raise HTTPException(
            status_code=409,
            detail=f"Transaksi harus berstatus {status_asal} untuk diproses.",
        )
    updated = (
        db.query(Peminjaman)
        .filter(Peminjaman.id == peminjaman.id, Peminjaman.status == status_asal)
        .update({Peminjaman.status: status_tujuan}, synchronize_session=False)
    )  # FLOWCHART UPDATE: cegah transisi ganda yang bersamaan.
    if updated != 1:
        raise HTTPException(
            status_code=409,
            detail=f"Transaksi harus berstatus {status_asal} untuk diproses.",
        )
    peminjaman.status = (
        status_tujuan  # FLOWCHART UPDATE: sinkronkan status pada objek ORM.
    )


@router.get("", response_model=list[PeminjamanResponse])
def list_peminjaman(
    status_transaksi: str | None = Query(default=None, alias="status", min_length=1),
    user_id: int | None = Query(default=None, gt=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[Peminjaman]:
    query = db.query(Peminjaman)
    if current_user.role.casefold() != "admin":
        query = query.filter(Peminjaman.user_id == current_user.id)
    elif user_id is not None:
        query = query.filter(Peminjaman.user_id == user_id)
    if status_transaksi:
        query = query.filter(Peminjaman.status == status_transaksi)
    return query.order_by(Peminjaman.tanggal_pinjam.desc(), Peminjaman.id.desc()).all()


@router.get("/count-pending")  # BADGE NOTIF: endpoint hitung pengajuan berstatus Menunggu.
def count_pending_peminjaman(
    db: Session = Depends(get_db),
    _admin: User = Depends(get_admin_user),
) -> dict[str, int]:
    # BADGE NOTIF: hanya Admin yang dapat melihat jumlah pengajuan menunggu.
    count = (
        db.query(Peminjaman.id)
        .filter(Peminjaman.status == "Menunggu")
        .count()
    )
    return {"count": count}


@router.get("/{peminjaman_id}", response_model=PeminjamanResponse)
def get_peminjaman(
    peminjaman_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Peminjaman:
    peminjaman = _get_peminjaman(db, peminjaman_id)
    if (
        current_user.role.casefold() != "admin"
        and peminjaman.user_id != current_user.id
    ):
        raise HTTPException(status_code=403, detail="Akses transaksi ditolak")
    return peminjaman


@router.get("/{peminjaman_id}/bukti")
@router.get("/{peminjaman_id}/struk")
def export_bukti_peminjaman(
    peminjaman_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    loan = get_peminjaman(peminjaman_id, db, current_user)
    # FIX STRUK ROLE: endpoint struk hanya untuk role User dan status yang sudah disetujui atau sesudahnya.
    if current_user.role.casefold() != "user":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Struk peminjaman hanya tersedia untuk role User",
        )
    if loan.status not in {"Disetujui", "Dipinjam", "Dikembalikan"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Struk hanya tersedia setelah pengajuan disetujui",
        )
    filename_code = re.sub(r"[^A-Za-z0-9_-]", "_", loan.kode_peminjaman)
    return StreamingResponse(
        build_loan_receipt(loan),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="bukti-{filename_code}.pdf"',
            "Cache-Control": "no-store",
        },
    )


@router.post("", response_model=PeminjamanResponse, status_code=status.HTTP_201_CREATED)
def create_peminjaman(
    payload: PeminjamanCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Peminjaman:
    if current_user.role.casefold() == "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin tidak diizinkan mengajukan peminjaman.",
        )

    requested = {item.barang_id: item.jumlah for item in payload.items}
    tanggal_pinjam = payload.tanggal_pinjam or datetime.now()
    try:
        for _ in range(10):
            # RACE CONDITION FIX: Lock requested rows in stable order before reading stock.
            barangs = (
                db.query(Barang)
                .filter(
                    Barang.id.in_(requested),
                    Barang.is_active.is_(True),  # SOFT DELETE: archived items cannot be newly borrowed.
                )
                .order_by(Barang.id)
                .with_for_update()
                .all()
            )
            barang_by_id = {barang.id: barang for barang in barangs}
            missing_ids = requested.keys() - barang_by_id.keys()
            if missing_ids:
                raise HTTPException(
                    status_code=404,
                    detail=f"Barang tidak ditemukan: {', '.join(map(str, sorted(missing_ids)))}",
                )
            # RACE CONDITION FIX: Check stock only after the requested rows are locked.
            if any(barang.stok < requested[barang.id] for barang in barangs):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Stok tidak mencukupi",
                )

            # RACE CONDITION FIX: Reserve every item in the same transaction as the loan.
            for barang in barangs:
                barang.stok -= requested[barang.id]

            kode_peminjaman = _generate_kode_peminjaman(db, tanggal_pinjam)
            peminjaman = Peminjaman(
                kode_peminjaman=kode_peminjaman,
                user_id=current_user.id,
                tanggal_pinjam=tanggal_pinjam,
                tanggal_kembali=payload.tanggal_kembali,
                keterangan=payload.keterangan,
                status="Menunggu",  # FLOWCHART UPDATE: status awal hanya ditetapkan server.
                items=[
                    DetailPeminjaman(
                        barang_id=item.barang_id,
                        jumlah=item.jumlah,
                        kondisi_saat_pinjam=barang_by_id[item.barang_id].kondisi,
                    )
                    for item in payload.items
                ],
            )
            db.add(peminjaman)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                if (
                    db.query(Peminjaman.id)
                    .filter(Peminjaman.kode_peminjaman == kode_peminjaman)
                    .first()
                ):
                    continue
                raise
            db.refresh(peminjaman)
            return peminjaman

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Tidak dapat membuat kode transaksi unik. Silakan coba lagi.",
        )
    except Exception:
        # RACE CONDITION FIX: Roll back failed validation, persistence, and retry operations.
        db.rollback()
        raise


@router.put("/{peminjaman_id}/approve", response_model=PeminjamanResponse)
def approve_peminjaman(
    peminjaman_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
) -> Peminjaman:
    peminjaman = _get_peminjaman(db, peminjaman_id)
    if peminjaman.status != "Menunggu":
        raise HTTPException(status_code=409, detail="Transaksi bukan pengajuan aktif")
    items = sorted(peminjaman.items, key=lambda item: item.barang_id)
    item_summary = ", ".join(item.barang.nama_barang for item in items)

    # RACE CONDITION FIX: Stock was reserved during POST; approval must not deduct it again.
    # FLOWCHART UPDATE: persetujuan hanya mengubah Menunggu menjadi Disetujui.
    _transisikan_status(db, peminjaman, "Menunggu", "Disetujui")
    log_aktivitas(
        db,
        admin,
        "Setujui Peminjaman",
        "Peminjaman",
        f"{peminjaman.kode_peminjaman} / {item_summary}",
        "Stok telah dicadangkan saat pengajuan.",
        request.client.host if request.client else None,
    )
    _buat_notifikasi(
        db,
        peminjaman.user_id,
        f"Peminjaman {peminjaman.kode_peminjaman} disetujui. "
        "Silakan datang ke laboratorium untuk mengambil barang Anda.",  # FITUR BARU: arahkan peminjam setelah persetujuan.
    )
    db.commit()
    db.refresh(peminjaman)
    return peminjaman


@router.put("/{peminjaman_id}/reject", response_model=PeminjamanResponse)
def reject_peminjaman(
    peminjaman_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
) -> Peminjaman:
    peminjaman = _get_peminjaman(db, peminjaman_id)
    items = sorted(peminjaman.items, key=lambda item: item.barang_id)
    barang_ids = sorted({item.barang_id for item in items})
    barangs = (
        db.query(Barang)
        .filter(Barang.id.in_(barang_ids))
        .order_by(Barang.id)
        .with_for_update()
        .all()
    )
    barang_by_id = {barang.id: barang for barang in barangs}
    if len(barang_by_id) != len(barang_ids):
        raise HTTPException(status_code=404, detail="Barang tidak ditemukan")

    # FLOWCHART UPDATE: penolakan hanya dapat dilakukan dari Menunggu.
    _transisikan_status(db, peminjaman, "Menunggu", "Ditolak")
    # RACE CONDITION FIX: Return the reservation to stock when rejecting a multi-item request.
    for item in items:
        barang_by_id[item.barang_id].stok += item.jumlah
    item_names = ", ".join(barang_by_id[item.barang_id].nama_barang for item in items)
    log_aktivitas(
        db,
        admin,
        "Tolak Peminjaman",
        "Peminjaman",
        f"{peminjaman.kode_peminjaman} / {item_names}",
        "Pengajuan peminjaman ditolak; reservasi stok dilepas.",
        request.client.host if request.client else None,
    )
    _buat_notifikasi(
        db,
        peminjaman.user_id,
        "Mohon maaf, pesanan Anda telah ditolak. Silakan hubungi pihak laboran "
        "untuk keterangan lebih lanjut.",  # FITUR BARU: gunakan pesan penolakan terbaru.
    )
    db.commit()
    db.refresh(peminjaman)
    return peminjaman


# FLOWCHART UPDATE: endpoint admin untuk mencatat penyerahan barang.
@router.put("/{peminjaman_id}/serahkan", response_model=PeminjamanResponse)
def serahkan_peminjaman(
    peminjaman_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
) -> Peminjaman:
    peminjaman = _get_peminjaman(db, peminjaman_id)
    # FLOWCHART UPDATE: penyerahan hanya mengubah Disetujui menjadi Dipinjam.
    _transisikan_status(db, peminjaman, "Disetujui", "Dipinjam")
    log_aktivitas(
        db,
        admin,
        "Serahkan Barang",
        "Peminjaman",
        peminjaman.kode_peminjaman,
        "Barang diserahkan kepada peminjam.",
        request.client.host if request.client else None,
    )
    _buat_notifikasi(
        db,
        peminjaman.user_id,
        f"Barang untuk peminjaman {peminjaman.kode_peminjaman} telah diserahkan.",
    )
    db.commit()
    db.refresh(peminjaman)
    return peminjaman


@router.put("/{peminjaman_id}/return", response_model=PeminjamanResponse)
def return_peminjaman(
    peminjaman_id: int,
    payload: PeminjamanReturn,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(get_admin_user),
) -> Peminjaman:
    peminjaman = _get_peminjaman(db, peminjaman_id)
    # FLOWCHART UPDATE: pengembalian hanya dapat dilakukan setelah barang Dipinjam.
    if peminjaman.status != "Dipinjam":
        raise HTTPException(
            status_code=409, detail="Transaksi tidak dalam status Dipinjam"
        )
    total_dipinjam = sum(item.jumlah for item in peminjaman.items)
    if len(peminjaman.items) == 1:
        if payload.jumlah_kembali > total_dipinjam:
            raise HTTPException(
                status_code=422,
                detail="Jumlah kembali tidak boleh melebihi jumlah yang dipinjam",
            )
        if payload.kondisi_kembali != "Hilang" and payload.jumlah_kembali == 0:
            raise HTTPException(
                status_code=422,
                detail="Jumlah diterima harus lebih dari 0 kecuali barang hilang",
            )
        if payload.kondisi_kembali == "Hilang" and payload.jumlah_kembali != 0:
            raise HTTPException(
                status_code=422,
                detail="Jumlah diterima harus 0 jika barang ditandai hilang",
            )
    else:
        if payload.kondisi_kembali == "Hilang":
            if payload.jumlah_kembali != 0:
                raise HTTPException(
                    status_code=422,
                    detail="Jumlah diterima harus 0 jika semua barang ditandai hilang",
                )
        elif payload.jumlah_kembali != total_dipinjam:
            raise HTTPException(
                status_code=422,
                detail="Semua barang dalam transaksi harus dikembalikan sekaligus",
            )
    catatan_admin = payload.catatan_admin.strip() if payload.catatan_admin else None
    if payload.kondisi_kembali != "Baik" and not catatan_admin:
        raise HTTPException(
            status_code=422,
            detail="Catatan admin wajib diisi jika kondisi bukan Baik",
        )
    barang_ids = sorted({item.barang_id for item in peminjaman.items})
    barangs = (
        db.query(Barang)
        .filter(Barang.id.in_(barang_ids))
        .order_by(Barang.id)
        .with_for_update()
        .all()
    )
    barang_by_id = {barang.id: barang for barang in barangs}
    if len(barang_by_id) != len(barang_ids):
        raise HTTPException(status_code=404, detail="Barang tidak ditemukan")

    # FLOWCHART UPDATE: pengembalian hanya mengubah Dipinjam menjadi Dikembalikan.
    _transisikan_status(db, peminjaman, "Dipinjam", "Dikembalikan")
    planned_date = (
        peminjaman.tanggal_kembali.date() if peminjaman.tanggal_kembali else None
    )
    late_days = max(0, (date.today() - planned_date).days) if planned_date else 0
    stock_changes = []
    if payload.kondisi_kembali != "Hilang":
        for item in peminjaman.items:
            barang = barang_by_id[item.barang_id]
            previous_stock = barang.stok
            jumlah_per_barang = (
                payload.jumlah_kembali if len(peminjaman.items) == 1 else item.jumlah
            )
            barang.stok += jumlah_per_barang
            if payload.kondisi_kembali == "Rusak Berat":
                barang.kondisi = "Perawatan"
            stock_changes.append(
                f"{barang.nama_barang} {previous_stock} → {barang.stok} "
                f"({jumlah_per_barang} unit)"
            )

    peminjaman.kondisi_kembali = payload.kondisi_kembali
    peminjaman.jumlah_kembali = payload.jumlah_kembali
    peminjaman.tanggal_kembali_aktual = datetime.now()
    peminjaman.catatan_admin = catatan_admin
    peminjaman.terlambat_hari = late_days
    peminjaman.denda = 0
    peminjaman.diproses_oleh = admin.id
    log_aktivitas(
        db,
        admin,
        "Proses Pengembalian",
        "Peminjaman",
        f"{peminjaman.kode_peminjaman} / "
        + ", ".join(item.barang.nama_barang for item in peminjaman.items),
        (
            f"Kondisi {payload.kondisi_kembali}; jumlah diterima "
            f"{peminjaman.jumlah_kembali}/{total_dipinjam}; stok "
            + ("; ".join(stock_changes) if stock_changes else "tidak berubah (hilang)")
            + f"; terlambat {late_days} hari."
        ),
        request.client.host if request.client else None,
    )
    _buat_notifikasi(
        db,
        peminjaman.user_id,
        f"Pengembalian peminjaman {peminjaman.kode_peminjaman} telah dicatat "
        f"dengan kondisi {payload.kondisi_kembali}.",
    )
    db.commit()
    db.refresh(peminjaman)
    return peminjaman
