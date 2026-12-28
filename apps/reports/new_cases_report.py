import csv
import io
from datetime import date

import openpyxl
from django.http import HttpResponse
from django.utils import timezone
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from apps.core.models import PrintTemplateConfig
from apps.scheduler.models import MachineDailyPatientEntry, TreatmentSchedule


REPORT_HEADERS = [
    "#",
    "Date of Actual Start",
    "Date of Intended Start",
    "MR No.",
    "Patient Name",
    "Diagnosis",
    "Dose / Fractionation",
    "Date of Simulation",
    "Regular / Emergency / Vacant / Off Slot",
    "Consultant Name",
]

SUMMARY_HEADERS = [
    "Consultant Name",
    "Regular slot",
    "Emergency/vacant slot",
    "Off slot",
    "Total",
]


def _pick_matching_schedule(schedules_list, machine_id, stat_date, prefer_emergency=False):
    """Selects the closest matching Teletherapy TreatmentSchedule for a daily RTT new-patient entry."""
    if not schedules_list:
        return None

    def _score(s):
        st = (s.status or '').strip()
        is_cancelled = 1 if st == 'Cancelled' else 0
        is_draft = 1 if st == 'Draft' else 0
        mach_mismatch = 0 if (machine_id and s.machine_id == machine_id) else 1
        is_em = bool(s.is_emergency_slot or st in ('Emergency', 'Vacant'))
        emerg_mismatch = 0 if (prefer_emergency == is_em) else 1
        ref_dt = s.date_of_start or s.intended_start_date or s.original_scheduled_date or s.date_of_sim
        day_diff = abs((ref_dt - stat_date).days) if (ref_dt and stat_date) else 99999
        return (is_cancelled, is_draft, mach_mismatch, emerg_mismatch, day_diff, -s.id)

    return min(schedules_list, key=_score)


def _format_dose_fractionation(sched):
    """Formats planned dose (Gy) and fraction count concisely."""
    if not sched:
        return "-"
    dose = sched.dose_planned
    fracs = sched.no_of_fractions
    dose_str = ""
    if dose is not None:
        normalized = dose.normalize()
        dose_str = format(normalized, 'f')
        if '.' in dose_str:
            dose_str = dose_str.rstrip('0').rstrip('.')
    if dose_str and fracs:
        return f"{dose_str} Gy / {fracs} Fr"
    if dose_str:
        return f"{dose_str} Gy"
    if fracs:
        return f"{fracs} Fr"
    return "-"


def build_new_cases_started_data(start_date, end_date, machine_id=None, status_filter='all'):
    """
    Builds row-by-row 'New Cases Started Per Day' records from RTT MachineDailyPatientEntry
    plus a consolidated consultant-wise slot summary for [start_date, end_date].
    """
    qs = MachineDailyPatientEntry.objects.select_related(
        'daily_stat',
        'daily_stat__machine',
        'daily_stat__entered_by',
        'daily_stat__approved_by',
        'patient',
        'patient__primary_consultant',
        'shift',
    ).filter(
        entry_type='new_patient',
        daily_stat__stat_date__range=[start_date, end_date],
    )

    if machine_id:
        qs = qs.filter(daily_stat__machine_id=machine_id)
    if status_filter in ('Approved', 'Pending'):
        qs = qs.filter(daily_stat__status=status_filter)

    entries = list(
        qs.order_by(
            'daily_stat__stat_date',
            'daily_stat__machine__display_order',
            'daily_stat__machine__name',
            'id',
        )
    )

    patient_ids = sorted({e.patient_id for e in entries if e.patient_id})
    schedules_by_pt = {}
    if patient_ids:
        for i in range(0, len(patient_ids), 500):
            batch_ids = patient_ids[i:i + 500]
            for s in TreatmentSchedule.objects.filter(
                patient_id__in=batch_ids,
                treatment_type='Teletherapy',
            ).select_related('machine', 'shift'):
                schedules_by_pt.setdefault(s.patient_id, []).append(s)

    rows = []
    summary_map = {}

    for idx, entry in enumerate(entries, start=1):
        stat_dt = entry.daily_stat.stat_date
        mach = entry.daily_stat.machine
        pt = entry.patient
        slot_label = entry.slot_type_display
        prefer_emerg = (slot_label == 'Emergency/vacant slot')

        matched_sched = _pick_matching_schedule(
            schedules_by_pt.get(entry.patient_id, []),
            machine_id=mach.id if mach else None,
            stat_date=stat_dt,
            prefer_emergency=prefer_emerg,
        )

        intended_dt = None
        sim_dt = None
        if matched_sched:
            intended_dt = (
                matched_sched.date_of_start
                or matched_sched.intended_start_date
                or matched_sched.original_scheduled_date
            )
            sim_dt = matched_sched.date_of_sim

        pt_name = pt.pt_name if pt else (entry.patient_name or "-")
        diagnosis = (pt.diagnosis if (pt and pt.diagnosis) else entry.diagnosis) or "-"
        consultant_name = (
            pt.primary_consultant.name
            if (pt and pt.primary_consultant and pt.primary_consultant.name)
            else "Unassigned"
        )

        rows.append({
            'sl_no': idx,
            'actual_start_date': stat_dt,
            'actual_start_str': stat_dt.strftime('%d-%m-%Y') if stat_dt else "-",
            'intended_start_date': intended_dt,
            'intended_start_str': intended_dt.strftime('%d-%m-%Y') if intended_dt else "-",
            'mr_no': entry.mr_no,
            'patient_id': pt.id if pt else None,
            'patient_name': pt_name,
            'diagnosis': diagnosis,
            'dose_fractionation': _format_dose_fractionation(matched_sched),
            'simulation_date': sim_dt,
            'simulation_date_str': sim_dt.strftime('%d-%m-%Y') if sim_dt else "-",
            'slot_type': slot_label,
            'consultant_name': consultant_name,
            'machine_name': mach.name if mach else "-",
            'entry_status': entry.daily_stat.status,
        })

        bucket = summary_map.setdefault(consultant_name, {
            'consultant': consultant_name,
            'regular': 0,
            'emergency': 0,
            'off_slot': 0,
            'total': 0,
        })
        if slot_label == 'Emergency/vacant slot':
            bucket['emergency'] += 1
        elif slot_label == 'Off slot':
            bucket['off_slot'] += 1
        else:
            bucket['regular'] += 1
        bucket['total'] += 1

    consultant_summary = sorted(
        summary_map.values(),
        key=lambda r: (1 if r['consultant'] == 'Unassigned' else 0, r['consultant'].lower()),
    )

    totals = {
        'regular': sum(r['regular'] for r in consultant_summary),
        'emergency': sum(r['emergency'] for r in consultant_summary),
        'off_slot': sum(r['off_slot'] for r in consultant_summary),
        'total': sum(r['total'] for r in consultant_summary),
    }

    return {
        'rows': rows,
        'total_count': len(rows),
        'consultant_summary': consultant_summary,
        'summary_totals': totals,
    }


def export_new_cases_started_csv(data, start_date, end_date, machine_label="All Machines", status_label="All"):
    """Exports New Cases Started Per Day + Consolidated Consultant Summary to CSV."""
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="New_Cases_Started_{start_date.isoformat()}_to_{end_date.isoformat()}.csv"'
    )
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow([
        f"KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY - NEW CASES STARTED PER DAY ({start_date.strftime('%d-%b-%Y')} to {end_date.strftime('%d-%b-%Y')})"
    ])
    writer.writerow([f"Machine: {machine_label} | RTT Entry Status: {status_label} | Total Cases: {data['total_count']}"])
    writer.writerow([])
    writer.writerow(REPORT_HEADERS)

    for r in data['rows']:
        writer.writerow([
            r['sl_no'],
            r['actual_start_str'],
            r['intended_start_str'],
            r['mr_no'],
            r['patient_name'],
            r['diagnosis'],
            r['dose_fractionation'],
            r['simulation_date_str'],
            r['slot_type'],
            r['consultant_name'],
        ])

    writer.writerow([])
    writer.writerow([
        f"CONSOLIDATED CONSULTANT-WISE SLOT SUMMARY ({start_date.strftime('%d-%b-%Y')} to {end_date.strftime('%d-%b-%Y')})"
    ])
    writer.writerow(SUMMARY_HEADERS)
    for cs in data['consultant_summary']:
        writer.writerow([
            cs['consultant'],
            cs['regular'],
            cs['emergency'],
            cs['off_slot'],
            cs['total'],
        ])
    t = data['summary_totals']
    writer.writerow(["Grand Total", t['regular'], t['emergency'], t['off_slot'], t['total']])
    return response


def export_new_cases_started_excel(data, start_date, end_date, machine_label="All Machines", status_label="All"):
    """Exports New Cases Started Per Day (Sheet 1) and Consolidated Consultant Summary (Sheet 2) as .xlsx."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "New Cases Started"

    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells('A1:J1')
    ws['A1'] = "KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY - NEW CASES STARTED PER DAY"
    ws['A1'].font = Font(name="Calibri", size=13, bold=True, color="FFFFFF")
    ws['A1'].fill = PatternFill(start_color="003366", end_color="003366", fill_type="solid")
    ws['A1'].alignment = Alignment(horizontal="center", vertical="center")

    ws.merge_cells('A2:J2')
    ws['A2'] = (
        f"Period: {start_date.strftime('%d-%b-%Y')} to {end_date.strftime('%d-%b-%Y')} | "
        f"Machine: {machine_label} | Status: {status_label} | Total Cases: {data['total_count']}"
    )
    ws['A2'].font = Font(name="Calibri", size=10.5, bold=True, color="0F172A")
    ws['A2'].fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    ws['A2'].alignment = Alignment(horizontal="center", vertical="center")

    ws.append([])
    ws.append(REPORT_HEADERS)

    hdr_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    hdr_fill = PatternFill(start_color="0F4C81", end_color="0F4C81", fill_type="solid")
    for col_idx in range(1, len(REPORT_HEADERS) + 1):
        c = ws.cell(row=4, column=col_idx)
        c.font = hdr_font
        c.fill = hdr_fill
        c.border = border
        c.alignment = Alignment(horizontal="center" if col_idx in (1, 2, 3, 4, 8) else "left", vertical="center")

    for r in data['rows']:
        ws.append([
            r['sl_no'],
            r['actual_start_str'],
            r['intended_start_str'],
            r['mr_no'],
            r['patient_name'],
            r['diagnosis'],
            r['dose_fractionation'],
            r['simulation_date_str'],
            r['slot_type'],
            r['consultant_name'],
        ])
        row_idx = ws.max_row
        for col_idx in range(1, len(REPORT_HEADERS) + 1):
            c = ws.cell(row=row_idx, column=col_idx)
            c.font = Font(name="Calibri", size=10)
            c.border = border
            if col_idx in (1, 2, 3, 4, 8):
                c.alignment = Alignment(horizontal="center", vertical="center")
            else:
                c.alignment = Alignment(horizontal="left", vertical="center")

    for col in ws.columns:
        max_len = max((len(str(cell.value or '')) for cell in col), default=10)
        col_letter = get_column_letter(col[0].column)
        ws.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 42)

    # Sheet 2: Consolidated Consultant Summary
    ws2 = wb.create_sheet("Consultant Summary")
    ws2.merge_cells('A1:E1')
    ws2['A1'] = (
        f"CONSOLIDATED CONSULTANT-WISE SLOT SUMMARY ({start_date.strftime('%d-%b-%Y')} to {end_date.strftime('%d-%b-%Y')})"
    )
    ws2['A1'].font = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
    ws2['A1'].fill = PatternFill(start_color="003366", end_color="003366", fill_type="solid")
    ws2['A1'].alignment = Alignment(horizontal="center", vertical="center")

    ws2.append([])
    ws2.append(SUMMARY_HEADERS)
    for col_idx in range(1, len(SUMMARY_HEADERS) + 1):
        c = ws2.cell(row=3, column=col_idx)
        c.font = hdr_font
        c.fill = hdr_fill
        c.border = border
        c.alignment = Alignment(horizontal="left" if col_idx == 1 else "center", vertical="center")

    for cs in data['consultant_summary']:
        ws2.append([cs['consultant'], cs['regular'], cs['emergency'], cs['off_slot'], cs['total']])
        r_idx = ws2.max_row
        for col_idx in range(1, 6):
            c = ws2.cell(row=r_idx, column=col_idx)
            c.font = Font(name="Calibri", size=10, bold=(col_idx == 5))
            c.border = border
            c.alignment = Alignment(horizontal="left" if col_idx == 1 else "center", vertical="center")

    t = data['summary_totals']
    ws2.append(["Grand Total", t['regular'], t['emergency'], t['off_slot'], t['total']])
    tot_row = ws2.max_row
    tot_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
    for col_idx in range(1, 6):
        c = ws2.cell(row=tot_row, column=col_idx)
        c.font = Font(name="Calibri", size=10.5, bold=True, color="003366")
        c.fill = tot_fill
        c.border = border
        c.alignment = Alignment(horizontal="left" if col_idx == 1 else "center", vertical="center")

    for col in ws2.columns:
        max_len = max((len(str(cell.value or '')) for cell in col), default=12)
        col_letter = get_column_letter(col[0].column)
        ws2.column_dimensions[col_letter].width = max(max_len + 4, 16)

    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response['Content-Disposition'] = (
        f'attachment; filename="New_Cases_Started_{start_date.isoformat()}_to_{end_date.isoformat()}.xlsx"'
    )
    wb.save(response)
    return response


def export_new_cases_started_pdf(data, start_date, end_date, machine_label="All Machines", status_label="All", generated_by=None):
    """Exports A4 Landscape ReportLab PDF with New Cases Started Per Day and Consolidated Consultant Summary at end."""
    from xml.sax.saxutils import escape as xml_escape

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from apps.reports.views import ensure_calibri_registered

    cfg = PrintTemplateConfig.get_active()
    font_reg, font_bold = ensure_calibri_registered()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
    )

    styles = getSampleStyleSheet()
    inst_style = ParagraphStyle(
        'NcInst', parent=styles['Normal'], fontName=font_bold, fontSize=13, alignment=1, leading=16
    )
    dept_style = ParagraphStyle(
        'NcDept', parent=styles['Normal'], fontName=font_bold, fontSize=10.5, alignment=1, leading=14
    )
    title_style = ParagraphStyle(
        'NcTitle', parent=styles['Normal'], fontName=font_bold, fontSize=11, alignment=1,
        textColor=colors.HexColor('#003366'), leading=14
    )
    meta_style = ParagraphStyle(
        'NcMeta', parent=styles['Normal'], fontName=font_reg, fontSize=8.5, alignment=1,
        textColor=colors.HexColor('#334155'), leading=11
    )
    sec_style = ParagraphStyle(
        'NcSec', parent=styles['Normal'], fontName=font_bold, fontSize=10.5,
        textColor=colors.HexColor('#003366'), leading=14
    )
    th_style = ParagraphStyle(
        'NcTh', parent=styles['Normal'], fontName=font_bold, fontSize=8.2,
        textColor=colors.white, alignment=1, leading=10
    )
    th_left = ParagraphStyle(
        'NcThLeft', parent=th_style, alignment=0
    )
    td_style = ParagraphStyle(
        'NcTd', parent=styles['Normal'], fontName=font_reg, fontSize=8, leading=10, alignment=0
    )
    td_center = ParagraphStyle(
        'NcTdCenter', parent=td_style, alignment=1
    )
    td_bold = ParagraphStyle(
        'NcTdBold', parent=styles['Normal'], fontName=font_bold, fontSize=8.2, leading=10, alignment=0
    )
    td_bold_center = ParagraphStyle(
        'NcTdBoldCenter', parent=td_bold, alignment=1
    )

    elements = [
        Paragraph(xml_escape(cfg.header_line_1 or 'KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY'), inst_style),
        Paragraph(xml_escape(cfg.header_line_2 or 'Department of Radiation Oncology'), dept_style),
        Paragraph(
            f"New Cases Started Per Day ({start_date.strftime('%d-%b-%Y')} to {end_date.strftime('%d-%b-%Y')})",
            title_style,
        ),
        Paragraph(
            f"Machine: {xml_escape(machine_label)}  |  RTT Status: {xml_escape(status_label)}  |  Total New Cases: {data['total_count']}",
            meta_style,
        ),
        Spacer(1, 4 * mm),
    ]

    # Landscape A4 usable width: 297mm - 24mm = 273mm
    col_widths = [
        9 * mm,    # #
        22 * mm,   # Actual Start
        22 * mm,   # Intended Start
        22 * mm,   # MR No
        40 * mm,   # Patient Name
        46 * mm,   # Diagnosis
        26 * mm,   # Dose / Frac
        22 * mm,   # Sim Date
        32 * mm,   # Slot Type
        32 * mm,   # Consultant
    ]  # Total = 273mm

    main_headers = [
        Paragraph("#", th_style),
        Paragraph("Actual Start", th_style),
        Paragraph("Intended Start", th_style),
        Paragraph("MR No.", th_style),
        Paragraph("Patient Name", th_left),
        Paragraph("Diagnosis", th_left),
        Paragraph("Dose / Frac.", th_left),
        Paragraph("Sim. Date", th_style),
        Paragraph("Slot Type", th_left),
        Paragraph("Consultant", th_left),
    ]

    table_data = [main_headers]
    for r in data['rows']:
        table_data.append([
            Paragraph(str(r['sl_no']), td_center),
            Paragraph(xml_escape(r['actual_start_str']), td_center),
            Paragraph(xml_escape(r['intended_start_str']), td_center),
            Paragraph(xml_escape(str(r['mr_no'])), td_center),
            Paragraph(xml_escape(r['patient_name']), td_style),
            Paragraph(xml_escape(r['diagnosis']), td_style),
            Paragraph(xml_escape(r['dose_fractionation']), td_style),
            Paragraph(xml_escape(r['simulation_date_str']), td_center),
            Paragraph(xml_escape(r['slot_type']), td_style),
            Paragraph(xml_escape(r['consultant_name']), td_style),
        ])

    if not data['rows']:
        table_data.append([
            Paragraph("No new cases started recorded in RTT stats for the selected date range.", td_center),
            "", "", "", "", "", "", "", "", "",
        ])

    main_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    main_style = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#003366')),
        ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#94a3b8')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 3),
        ('RIGHTPADDING', (0, 0), (-1, -1), 3),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8fafc')]),
    ]
    if not data['rows']:
        main_style.append(('SPAN', (0, 1), (-1, 1)))
    main_table.setStyle(TableStyle(main_style))
    elements.append(main_table)
    elements.append(Spacer(1, 6 * mm))

    # Consolidated Consultant Summary Table at the End
    summary_title = Paragraph(
        f"Consolidated Report — Slot Type Breakdown by Consultant ({start_date.strftime('%d-%b-%Y')} to {end_date.strftime('%d-%b-%Y')})",
        sec_style,
    )
    sum_widths = [85 * mm, 38 * mm, 48 * mm, 34 * mm, 30 * mm]  # 235mm
    sum_rows = [[
        Paragraph("Consultant Name", th_left),
        Paragraph("Regular slot", th_style),
        Paragraph("Emergency/vacant slot", th_style),
        Paragraph("Off slot", th_style),
        Paragraph("Total", th_style),
    ]]

    for cs in data['consultant_summary']:
        sum_rows.append([
            Paragraph(xml_escape(cs['consultant']), td_style),
            Paragraph(str(cs['regular']), td_center),
            Paragraph(str(cs['emergency']), td_center),
            Paragraph(str(cs['off_slot']), td_center),
            Paragraph(str(cs['total']), td_bold_center),
        ])

    if not data['consultant_summary']:
        sum_rows.append([Paragraph("No consultant entries in selected range.", td_style), "0", "0", "0", "0"])

    t = data['summary_totals']
    sum_rows.append([
        Paragraph("Grand Total", td_bold),
        Paragraph(str(t['regular']), td_bold_center),
        Paragraph(str(t['emergency']), td_bold_center),
        Paragraph(str(t['off_slot']), td_bold_center),
        Paragraph(str(t['total']), td_bold_center),
    ])

    sum_table = Table(sum_rows, colWidths=sum_widths, repeatRows=1)
    sum_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0f4c81')),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#e2e8f0')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 3.5),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3.5),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
    ]))

    now_local = timezone.localtime()
    gen_name = ""
    if generated_by and getattr(generated_by, 'is_authenticated', False):
        prof = getattr(generated_by, 'profile', None)
        gen_name = f" | Generated by: {prof.display_name if prof else generated_by.username}"
    footer_p = Paragraph(
        f"Report Generated: {now_local.strftime('%d-%b-%Y %H:%M')}{xml_escape(gen_name)}",
        ParagraphStyle('NcFoot', parent=styles['Normal'], fontName=font_reg, fontSize=8, textColor=colors.HexColor('#64748b')),
    )

    elements.append(KeepTogether([summary_title, Spacer(1, 2 * mm), sum_table, Spacer(1, 4 * mm), footer_p]))
    doc.build(elements)

    buf.seek(0)
    resp = HttpResponse(buf.read(), content_type='application/pdf')
    resp['Content-Disposition'] = (
        f'inline; filename="New_Cases_Started_{start_date.isoformat()}_to_{end_date.isoformat()}.pdf"'
    )
    return resp
