from datetime import date, datetime, timedelta
import re

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect, render

from apps.core.permissions import get_four_months_ago, is_admin_only, is_admin_or_subadmin
from apps.scheduler.models import Machine, Shift, TreatmentSchedule


ROWS_PER_PRINT_PAGE = 59


def _default_schedule_window():
    today = date.today()
    days_until_monday = (7 - today.weekday()) % 7
    if days_until_monday == 0:
        days_until_monday = 7
    start_dt = today + timedelta(days=days_until_monday)
    y = start_dt.year
    m = start_dt.month + 6
    while m > 12:
        m -= 12
        y += 1
    end_dt = date(y, m, min(start_dt.day, 28))
    return start_dt, end_dt


def _parse_iso_date(raw_val, fallback):
    if not raw_val:
        return fallback
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw_val.strip(), fmt).date()
        except ValueError:
            continue
    return fallback


def _get_machine_shifts(machine, all_active_shifts):
    mapping = getattr(machine, 'mapping', None)
    if mapping and mapping.is_active:
        mapped = list(mapping.allowed_shifts.filter(is_active=True).order_by('display_order', 'name'))
        if mapped:
            return mapped
    return all_active_shifts


def _extract_backup_query_context(request):
    default_start, default_end = _default_schedule_window()
    start_date = _parse_iso_date(request.GET.get('start_date'), default_start)
    end_date = _parse_iso_date(request.GET.get('end_date'), default_end)
    if end_date < start_date:
        start_date, end_date = end_date, start_date

    is_admin = is_admin_only(request.user)
    four_months_ago = get_four_months_ago(date.today())
    if not is_admin:
        if start_date < four_months_ago:
            start_date = four_months_ago
        if end_date < four_months_ago:
            end_date = four_months_ago

    modality = (request.GET.get('modality') or 'Teletherapy').strip()
    if modality not in ('Teletherapy', 'Brachytherapy'):
        modality = 'Teletherapy'

    all_machines = Machine.objects.filter(
        is_active=True, treatment_mode=modality
    ).select_related('mapping').order_by('display_order', 'name')
    raw_machine_ids = request.GET.getlist('machines')
    if not raw_machine_ids:
        single_id = (request.GET.get('machine_id') or '').strip()
        if single_id and single_id.isdigit():
            raw_machine_ids = [single_id]

    valid_ids = [int(mid) for mid in raw_machine_ids if str(mid).isdigit()]
    if valid_ids:
        selected_machines = list(all_machines.filter(id__in=valid_ids))
    else:
        selected_machines = list(all_machines)

    all_active_shifts = list(Shift.objects.filter(is_active=True).order_by('display_order', 'name'))

    schedules = list(
        TreatmentSchedule.objects.filter(
            treatment_type=modality,
            machine__in=selected_machines,
            date_of_start__range=[start_date, end_date],
            is_emergency_slot=False,
        )
        .exclude(status__in=['Draft', 'Cancelled', 'Deferred', 'Emergency', 'Vacant'])
        .select_related('patient', 'patient__primary_consultant', 'machine', 'shift')
        .order_by('machine__display_order', 'machine__name', 'date_of_start', 'shift__display_order', 'patient__pt_name', 'id')
    )

    by_machine_date = {m.id: {} for m in selected_machines}
    patient_counts = {m.id: 0 for m in selected_machines}
    for s in schedules:
        if s.machine_id in by_machine_date:
            by_machine_date[s.machine_id].setdefault(s.date_of_start, []).append(s)
            patient_counts[s.machine_id] += 1

    # Calendar dates in range: every Mon-Fri weekday plus any weekend date that happens to have scheduled cases
    all_range_dates = []
    cur_dt = start_date
    while cur_dt <= end_date:
        all_range_dates.append(cur_dt)
        cur_dt += timedelta(days=1)

    machine_groups = []
    for m in selected_machines:
        m_shifts = _get_machine_shifts(m, all_active_shifts)
        shift_names = [sh.name for sh in m_shifts] or ['I', 'II']
        date_map = by_machine_date.get(m.id, {})

        # Build day-level blocks (preserving weekly spacers between ISO weeks)
        day_blocks = []
        prev_week = None
        for d in all_range_dates:
            day_scheds = date_map.get(d, [])
            is_weekday = d.weekday() < 5
            if not is_weekday and not day_scheds:
                continue

            iso_cal = d.isocalendar()
            cur_week = (iso_cal[0], iso_cal[1])
            if prev_week is not None and cur_week != prev_week:
                day_blocks.append([{'is_spacer': True}])
            prev_week = cur_week

            if day_scheds:
                block = []
                for s in day_scheds:
                    block.append({
                        'is_spacer': False,
                        'is_empty_slot': False,
                        'date_of_start': s.date_of_start,
                        'date_str': s.date_of_start.strftime('%d/%m/%y'),
                        'show_date_cell': True,
                        'date_rowspan': 1,
                        'shift': s.shift.name if s.shift else '-',
                        'mr_no': s.patient.mr_no,
                        'rt_no': s.patient.rt_no or '-',
                        'pt_name': s.patient.pt_name,
                        'diagnosis': s.patient.diagnosis or '-',
                        'consultant': s.patient.consultant_display,
                        'jr_resident': s.jr_resident or '',
                    })
                day_blocks.append(block)
            else:
                # Empty weekday: generate one row per active shift with Date_of_start vertically merged
                block = []
                total_sh = len(shift_names)
                for idx_sh, sh_name in enumerate(shift_names):
                    block.append({
                        'is_spacer': False,
                        'is_empty_slot': True,
                        'date_of_start': d,
                        'date_str': d.strftime('%d/%m/%y'),
                        'show_date_cell': (idx_sh == 0),
                        'date_rowspan': total_sh if idx_sh == 0 else 0,
                        'shift': sh_name,
                        'mr_no': '',
                        'rt_no': '',
                        'pt_name': '',
                        'diagnosis': '',
                        'consultant': '',
                        'jr_resident': '',
                    })
                day_blocks.append(block)

        # Flatten weekly_rows for Excel export
        weekly_rows = [row for blk in day_blocks for row in blk]

        # Paginate day_blocks cleanly by vertical row units (normal=1, empty slot=2x height, spacer=0.5)
        # without splitting any multi-shift merged date block across pages
        def _block_units(blk_items):
            total_u = 0.0
            for it in blk_items:
                if it.get('is_spacer'):
                    total_u += 0.5
                elif it.get('is_empty_slot'):
                    total_u += 2.0
                else:
                    total_u += 1.0
            return total_u

        pages = []
        current_page = []
        current_units = 0.0
        for blk in day_blocks:
            is_spacer_blk = len(blk) == 1 and blk[0]['is_spacer']
            if not current_page and is_spacer_blk:
                continue
            blk_units = _block_units(blk)
            if current_page and (current_units + blk_units) > ROWS_PER_PRINT_PAGE:
                while current_page and current_page[-1]['is_spacer']:
                    current_page.pop()
                if current_page:
                    pages.append(current_page)
                current_page = []
                current_units = 0.0
                if is_spacer_blk:
                    continue
            current_page.extend(blk)
            current_units += blk_units

        while current_page and current_page[-1]['is_spacer']:
            current_page.pop()
        if current_page:
            pages.append(current_page)

        if not pages:
            pages = [[]]

        machine_groups.append({
            'machine': m,
            'weekly_rows': weekly_rows,
            'patient_count': patient_counts.get(m.id, 0),
            'pages': pages,
            'total_pages': len(pages),
        })

    return {
        'start_date': start_date,
        'end_date': end_date,
        'start_date_str': start_date.isoformat(),
        'end_date_str': end_date.isoformat(),
        'modality': modality,
        'selected_machines': selected_machines,
        'selected_machine_ids': [str(m.id) for m in selected_machines],
        'machine_groups': machine_groups,
        'total_patients': len(schedules),
    }


def _safe_sheet_title(raw_name, used_titles):
    cleaned = re.sub(r'[\[\]\*\?:/\\]+', '-', (raw_name or 'Machine')).strip()
    base = cleaned[:31] or 'Sheet'
    candidate = base
    idx = 2
    while candidate in used_titles:
        suffix = f"_{idx}"
        candidate = f"{base[:31 - len(suffix)]}{suffix}"
        idx += 1
    used_titles.add(candidate)
    return candidate


@login_required
def backup_query_excel_export_view(request):
    """
    Exports Backup Treatment Schedule Workbook matching attached Query format:
    - Row 1 (A1:H1 merged): Machine Name
    - Row 2 (A2:H2, #C0C0C0 fill): Date_of_start, Shift, MR_No, RT_No, Pt_name, Diagnosis, Primary Consultant, Jr_Resident
    - DD/MM/YY date format
    - Weekday (Mon-Fri) blank shift slots merged vertically in Column A (Date_of_start)
    - Blank spacer row between ISO calendar weeks
    - A4 Portrait page setup with left 2.5 cm, right 0.5 cm margins
    Strictly restricted to Admin & SubAdmin.
    """
    if not is_admin_or_subadmin(request.user):
        messages.error(request, "Access restricted. Only Admin and SubAdmin can export the Backup Treatment Excel.")
        return redirect('dashboard')

    ctx = _extract_backup_query_context(request)
    wb = openpyxl.Workbook()
    default_ws = wb.active
    wb.remove(default_ws)

    headers = [
        'Date_of_start',
        'Shift',
        'MR_No',
        'RT_No',
        'Pt_name',
        'Diagnosis',
        'Primary Consultant',
        'Jr_Resident',
    ]

    title_font = Font(name="Calibri", size=14, bold=True, color="000000")
    header_font = Font(name="Calibri", size=8, bold=True, color="000000")
    header_fill = PatternFill(start_color="C0C0C0", end_color="C0C0C0", fill_type="solid")
    data_font = Font(name="Calibri", size=8, color="000000")
    thin_side = Side(style='thin', color='BFBFBF')
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    used_titles = set()
    for grp in ctx['machine_groups']:
        mach = grp['machine']
        ws = wb.create_sheet(title=_safe_sheet_title(mach.name, used_titles))

        # Row 1: Merged A1:H1 with Machine Name on top
        ws.merge_cells('A1:H1')
        ws['A1'] = mach.name
        ws['A1'].font = title_font
        ws['A1'].alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 20

        # Row 2: Column headers (#C0C0C0 fill, Calibri 8pt bold)
        for col_idx, h_text in enumerate(headers, start=1):
            c = ws.cell(row=2, column=col_idx, value=h_text)
            c.font = header_font
            c.fill = header_fill
            c.alignment = Alignment(horizontal="center" if col_idx <= 4 else "left", vertical="center", wrap_text=True)
            c.border = cell_border
        ws.row_dimensions[2].height = 22

        row_cursor = 3
        rows = grp['weekly_rows']
        idx = 0
        while idx < len(rows):
            item = rows[idx]
            if item['is_spacer']:
                # Blank spacer row between two weeks
                ws.row_dimensions[row_cursor].height = 9
                row_cursor += 1
                idx += 1
                continue

            if item.get('is_empty_slot') and item.get('date_rowspan', 1) > 1:
                span = item['date_rowspan']
                start_r = row_cursor
                end_r = row_cursor + span - 1
                for offset in range(span):
                    sub_item = rows[idx + offset]
                    r_num = row_cursor + offset
                    ws.row_dimensions[r_num].height = 15
                    if offset == 0:
                        c_dt = ws.cell(row=r_num, column=1, value=sub_item['date_of_start'])
                        c_dt.number_format = 'DD/MM/YY'
                    c_sh = ws.cell(row=r_num, column=2, value=sub_item['shift'])
                    for col_idx in range(1, 9):
                        cell_obj = ws.cell(row=r_num, column=col_idx)
                        cell_obj.font = data_font
                        cell_obj.border = cell_border
                        if col_idx <= 2:
                            cell_obj.alignment = Alignment(horizontal="center", vertical="center")
                ws.merge_cells(start_row=start_r, start_column=1, end_row=end_r, end_column=1)
                row_cursor += span
                idx += span
                continue

            rt_val = item['rt_no']
            if isinstance(rt_val, str) and rt_val.isdigit():
                rt_val = int(rt_val)

            vals = [
                item['date_of_start'],
                item['shift'],
                item['mr_no'],
                rt_val,
                item['pt_name'],
                item['diagnosis'],
                item['consultant'],
                item['jr_resident'],
            ]
            import math
            col_caps = [16, 16, 11, 11]
            est_lines = max(
                1,
                *(
                    math.ceil(max(len(str(v or '')), 1) / cap)
                    for v, cap in zip(vals[4:], col_caps)
                )
            )
            ws.row_dimensions[row_cursor].height = max(14, est_lines * 11)
            for col_idx, val in enumerate(vals, start=1):
                c = ws.cell(row=row_cursor, column=col_idx, value=val)
                c.font = data_font
                c.border = cell_border
                if col_idx == 1:
                    c.number_format = 'DD/MM/YY'
                    c.alignment = Alignment(horizontal="center", vertical="center")
                elif col_idx == 2:
                    c.alignment = Alignment(horizontal="center", vertical="center")
                elif col_idx in (3, 4):
                    c.alignment = Alignment(horizontal="center", vertical="center")
                else:
                    c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=(col_idx >= 5))
            row_cursor += 1
            idx += 1

        # Exact user-specified column widths (A-H)
        col_widths = {
            1: 7.17,   # Date_of_start
            2: 3.17,   # Shift
            3: 10.17,  # MR_No
            4: 6.17,   # RT_No
            5: 16.17,  # Pt_name
            6: 16.17,  # Diagnosis
            7: 11.17,  # Primary Consultant
            8: 11.17,  # Jr_Resident
        }
        for col_idx, exact_w in col_widths.items():
            letter = get_column_letter(col_idx)
            ws.column_dimensions[letter].width = exact_w

        ws.page_setup.orientation = ws.ORIENTATION_PORTRAIT
        ws.page_setup.paperSize = ws.PAPERSIZE_A4
        ws.page_margins.left = round(2.5 / 2.54, 4)
        ws.page_margins.right = round(0.5 / 2.54, 4)
        ws.page_margins.top = round(0.5 / 2.54, 4)
        ws.page_margins.bottom = round(0.5 / 2.54, 4)
        ws.sheet_properties.pageSetUpPr.fitToPage = True
        ws.page_setup.fitToWidth = 1
        ws.page_setup.fitToHeight = 1

    if not wb.sheetnames:
        ws = wb.create_sheet(title="Backup Schedule")
        ws.append(headers)

    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response['Content-Disposition'] = f'attachment; filename="Backup_Treatment_Schedule_{ctx["start_date_str"]}_to_{ctx["end_date_str"]}.xlsx"'
    wb.save(response)
    return response


@login_required
def backup_hardcopy_print_view(request):
    """
    Admin / SubAdmin Print Preview for Backup Hard Copy:
    - Shows each machine separately with Machine Name merged on top and weekly blank spacers
    - Defaults to printing 1 page per machine; user can adjust page count per machine live before printing.
    """
    if not is_admin_or_subadmin(request.user):
        messages.error(request, "Access restricted. Only Admin and SubAdmin can access Backup Hard Copy printout.")
        return redirect('dashboard')

    ctx = _extract_backup_query_context(request)
    return render(request, 'reports/print_backup_hardcopy.html', ctx)


@login_required
def backup_hardcopy_pdf_view(request):
    """
    Generates Backup Hard Copy A4 Portrait PDF:
    - Margins: Top 0.5cm, Right 0.5cm, Bottom 0.5cm, Left 2.5cm
    - Header (Machine Name): Calibri 14pt Bold
    - Table Headers & Rows: Calibri 8pt
    - Defaults to 1 page per machine unless overridden via `limits=id:count,...`
    """
    if not is_admin_or_subadmin(request.user):
        messages.error(request, "Access restricted. Only Admin and SubAdmin can export Backup Hard Copy PDF.")
        return redirect('dashboard')

    import io
    from xml.sax.saxutils import escape as xml_escape
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.pdfbase.pdfmetrics import stringWidth
    from reportlab.platypus import BaseDocTemplate, Frame, PageBreak, PageTemplate, Paragraph, Table, TableStyle
    from apps.reports.views import ensure_calibri_registered

    def _clip_cell_text(value, font_name, font_size, max_width_pt):
        """Truncate single-line text cleanly at the cell border without wrapping or overflow."""
        text = str(value or '').replace('\r', ' ').replace('\n', ' ').strip()
        if not text or stringWidth(text, font_name, font_size) <= max_width_pt:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if stringWidth(text[:mid], font_name, font_size) <= max_width_pt:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo]

    ctx = _extract_backup_query_context(request)
    calibri_reg, calibri_bold = ensure_calibri_registered()

    # Parse optional per-machine page limits (default = 1 page per machine)
    limit_map = {}
    raw_limits = (request.GET.get('limits') or '').strip()
    for part in raw_limits.split(','):
        if ':' not in part:
            continue
        m_id_s, cnt_s = part.split(':', 1)
        if m_id_s.strip().isdigit() and cnt_s.strip().isdigit():
            limit_map[int(m_id_s.strip())] = int(cnt_s.strip())

    buf = io.BytesIO()
    page_w, page_h = A4
    frame = Frame(
        2.5 * cm,
        0.5 * cm,
        page_w - 3.0 * cm,
        page_h - 1.0 * cm,
        leftPadding=0,
        rightPadding=0,
        topPadding=0,
        bottomPadding=0,
        id='backup_frame',
    )
    doc = BaseDocTemplate(buf, pagesize=A4)
    doc.addPageTemplates([PageTemplate(id='backup_a4', frames=[frame])])

    banner_style = ParagraphStyle(
        'BackupBanner',
        fontName=calibri_bold,
        fontSize=14,
        leading=17,
        alignment=TA_CENTER,
        textColor=colors.black,
    )
    th_style_left = ParagraphStyle(
        'BackupThL',
        fontName=calibri_bold,
        fontSize=8,
        leading=9.5,
        alignment=TA_LEFT,
        textColor=colors.black,
    )
    th_style_center = ParagraphStyle(
        'BackupThC',
        fontName=calibri_bold,
        fontSize=8,
        leading=9.5,
        alignment=TA_CENTER,
        textColor=colors.black,
    )
    td_style_center = ParagraphStyle(
        'BackupTdC',
        fontName=calibri_reg,
        fontSize=8,
        leading=9.5,
        alignment=TA_CENTER,
        textColor=colors.black,
    )

    # Exact A4 portrait usable width = 21.0 - 2.5 - 0.5 = 18.0 cm,
    # proportional to Excel column widths (7.17, 3.17, 10.17, 6.17, 16.17, 16.17, 11.17, 11.17)
    # with Shift slightly widened (0.90 cm) so "Shift" header stays on one line
    col_widths = [
        1.56 * cm,  # Date_of_start
        0.90 * cm,  # Shift
        2.22 * cm,  # MR_No
        1.35 * cm,  # RT_No
        3.53 * cm,  # Pt_name
        3.53 * cm,  # Diagnosis
        2.46 * cm,  # Primary Consultant
        2.45 * cm,  # Jr_Resident
    ]

    pages_to_render = []
    for grp in ctx['machine_groups']:
        mach = grp['machine']
        page_limit = limit_map.get(mach.id, 1)
        if page_limit <= 0:
            continue
        for p_idx, page_rows in enumerate(grp['pages'], start=1):
            if p_idx <= page_limit:
                pages_to_render.append((mach.name, page_rows))

    story = []
    for idx_page, (mach_name, page_rows) in enumerate(pages_to_render):
        if idx_page > 0:
            story.append(PageBreak())

        table_data = [
            [Paragraph(xml_escape(mach_name), banner_style), '', '', '', '', '', '', ''],
            [
                Paragraph('Date_of_<br/>start', th_style_center),
                Paragraph('Shift', th_style_center),
                Paragraph('MR_No', th_style_center),
                Paragraph('RT_No', th_style_center),
                Paragraph('Pt_name', th_style_left),
                Paragraph('Diagnosis', th_style_left),
                Paragraph('Primary<br/>Consultant', th_style_left),
                Paragraph('Jr_Resident', th_style_left),
            ],
        ]
        style_cmds = [
            ('SPAN', (0, 0), (7, 0)),
            ('ALIGN', (0, 0), (7, 0), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('BACKGROUND', (0, 0), (7, 0), colors.white),
            ('BACKGROUND', (0, 1), (7, 1), colors.HexColor('#C0C0C0')),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
            ('TOPPADDING', (0, 0), (7, 0), 3),
            ('BOTTOMPADDING', (0, 0), (7, 0), 4),
            ('TOPPADDING', (0, 1), (-1, -1), 1.5),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 1.5),
            ('LEFTPADDING', (0, 0), (-1, -1), 2),
            ('RIGHTPADDING', (0, 0), (-1, -1), 2),
            ('FONTNAME', (0, 2), (-1, -1), calibri_reg),
            ('FONTSIZE', (0, 2), (-1, -1), 8),
            ('LEADING', (0, 2), (-1, -1), 9.5),
            ('TEXTCOLOR', (0, 2), (-1, -1), colors.black),
            ('ALIGN', (0, 2), (3, -1), 'CENTER'),
            ('ALIGN', (4, 2), (7, -1), 'LEFT'),
        ]
        row_heights = [20, 22]

        if not page_rows:
            table_data.append([Paragraph(f"No scheduled patient starts for {xml_escape(mach_name)} in this date range.", td_style_center), '', '', '', '', '', '', ''])
            style_cmds.append(('SPAN', (0, 2), (7, 2)))
            row_heights.append(22)
        else:
            cell_pad_pt = 4.5
            r_cursor = 2
            for item in page_rows:
                if item['is_spacer']:
                    table_data.append(['', '', '', '', '', '', '', ''])
                    style_cmds.append(('BACKGROUND', (0, r_cursor), (7, r_cursor), colors.HexColor('#FAFAFA')))
                    style_cmds.append(('TOPPADDING', (0, r_cursor), (7, r_cursor), 0))
                    style_cmds.append(('BOTTOMPADDING', (0, r_cursor), (7, r_cursor), 0))
                    row_heights.append(7)
                    r_cursor += 1
                    continue

                raw_cells = [
                    item['date_str'] if item.get('show_date_cell', True) else '',
                    item['shift'],
                    item['mr_no'],
                    item['rt_no'],
                    str(item['pt_name'] or '').strip().title(),
                    str(item['diagnosis'] or '').strip().title(),
                    item['consultant'],
                    item['jr_resident'],
                ]
                clipped_row = [
                    _clip_cell_text(val, calibri_reg, 8, max(8.0, col_widths[c_idx] - cell_pad_pt)) if val != '' else ''
                    for c_idx, val in enumerate(raw_cells)
                ]
                table_data.append(clipped_row)
                if item.get('show_date_cell') and item.get('date_rowspan', 1) > 1:
                    span_n = item['date_rowspan']
                    style_cmds.append(('SPAN', (0, r_cursor), (0, r_cursor + span_n - 1)))
                row_heights.append(26 if item.get('is_empty_slot') else 13)
                r_cursor += 1

        tbl = Table(table_data, colWidths=col_widths, rowHeights=row_heights, repeatRows=2)
        tbl.setStyle(TableStyle(style_cmds))
        story.append(tbl)

    if not story:
        story.append(Paragraph("No machines selected to print.", banner_style))

    doc.build(story)
    pdf_bytes = buf.getvalue()
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="Backup_Hard_Copy_{ctx["start_date_str"]}_to_{ctx["end_date_str"]}.pdf"'
    return response
