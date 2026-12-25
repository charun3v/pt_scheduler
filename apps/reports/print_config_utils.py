import io
import os
import re
from datetime import date, datetime
from types import SimpleNamespace


def format_ref_code_with_year(prefix, target_date=None):
    """Populates current year into outward reference patterns such as /20___, /20__, {year}, or {yy}."""
    raw = str(prefix or '').strip()
    yr = (target_date or date.today()).year
    yr4 = str(yr)
    yr2 = yr4[-2:]
    if '{year}' in raw or '{yy}' in raw:
        raw = raw.replace('{year}', yr4).replace('{yy}', yr2)
    raw = re.sub(r'20_+', yr4, raw)
    return raw


# Map logical font family names -> TTF variants, ReportLab Type1 fallbacks, and CSS stacks
_FONT_META = {
    'Helvetica': {
        'css': "Helvetica, Arial, sans-serif",
        'fallback': {
            (False, False): 'Helvetica',
            (True, False): 'Helvetica-Bold',
            (False, True): 'Helvetica-Oblique',
            (True, True): 'Helvetica-BoldOblique',
        },
        'ttf': {},
    },
    'Calibri': {
        'css': "Calibri, 'Segoe UI', Arial, sans-serif",
        'fallback': {
            (False, False): 'Helvetica',
            (True, False): 'Helvetica-Bold',
            (False, True): 'Helvetica-Oblique',
            (True, True): 'Helvetica-BoldOblique',
        },
        'ttf': {
            (False, False): ('Calibri', ['calibri.ttf', 'Calibri.ttf']),
            (True, False): ('Calibri-Bold', ['calibrib.ttf', 'CalibriB.ttf']),
            (False, True): ('Calibri-Italic', ['calibrii.ttf', 'CalibriI.ttf']),
            (True, True): ('Calibri-BoldItalic', ['calibriz.ttf', 'CalibriZ.ttf']),
        },
    },
    'Arial': {
        'css': "Arial, Helvetica, sans-serif",
        'fallback': {
            (False, False): 'Helvetica',
            (True, False): 'Helvetica-Bold',
            (False, True): 'Helvetica-Oblique',
            (True, True): 'Helvetica-BoldOblique',
        },
        'ttf': {
            (False, False): ('Arial-Reg', ['arial.ttf', 'Arial.ttf']),
            (True, False): ('Arial-Bold', ['arialbd.ttf', 'Arialbd.ttf']),
            (False, True): ('Arial-Italic', ['ariali.ttf', 'Ariali.ttf']),
            (True, True): ('Arial-BoldItalic', ['arialbi.ttf', 'Arialbi.ttf']),
        },
    },
    'Times New Roman': {
        'css': "'Times New Roman', Times, serif",
        'fallback': {
            (False, False): 'Times-Roman',
            (True, False): 'Times-Bold',
            (False, True): 'Times-Italic',
            (True, True): 'Times-BoldItalic',
        },
        'ttf': {
            (False, False): ('TimesNewRoman-Reg', ['times.ttf', 'Times.ttf']),
            (True, False): ('TimesNewRoman-Bold', ['timesbd.ttf', 'Timesbd.ttf']),
            (False, True): ('TimesNewRoman-Italic', ['timesi.ttf', 'Timesi.ttf']),
            (True, True): ('TimesNewRoman-BoldItalic', ['timesbi.ttf', 'Timesbi.ttf']),
        },
    },
    'Courier': {
        'css': "'Courier New', Courier, monospace",
        'fallback': {
            (False, False): 'Courier',
            (True, False): 'Courier-Bold',
            (False, True): 'Courier-Oblique',
            (True, True): 'Courier-BoldOblique',
        },
        'ttf': {
            (False, False): ('CourierNew-Reg', ['cour.ttf', 'Cour.ttf']),
            (True, False): ('CourierNew-Bold', ['courbd.ttf', 'Courbd.ttf']),
            (False, True): ('CourierNew-Italic', ['couri.ttf', 'Couri.ttf']),
            (True, True): ('CourierNew-BoldItalic', ['courbi.ttf', 'Courbi.ttf']),
        },
    },
    'Georgia': {
        'css': "Georgia, 'Times New Roman', serif",
        'fallback': {
            (False, False): 'Times-Roman',
            (True, False): 'Times-Bold',
            (False, True): 'Times-Italic',
            (True, True): 'Times-BoldItalic',
        },
        'ttf': {
            (False, False): ('Georgia-Reg', ['georgia.ttf', 'Georgia.ttf']),
            (True, False): ('Georgia-Bold', ['georgiab.ttf', 'Georgiab.ttf']),
            (False, True): ('Georgia-Italic', ['georgiai.ttf', 'Georgiai.ttf']),
            (True, True): ('Georgia-BoldItalic', ['georgiaz.ttf', 'Georgiaz.ttf']),
        },
    },
    'Verdana': {
        'css': "Verdana, Geneva, sans-serif",
        'fallback': {
            (False, False): 'Helvetica',
            (True, False): 'Helvetica-Bold',
            (False, True): 'Helvetica-Oblique',
            (True, True): 'Helvetica-BoldOblique',
        },
        'ttf': {
            (False, False): ('Verdana-Reg', ['verdana.ttf', 'Verdana.ttf']),
            (True, False): ('Verdana-Bold', ['verdanab.ttf', 'Verdanab.ttf']),
            (False, True): ('Verdana-Italic', ['verdanai.ttf', 'Verdanai.ttf']),
            (True, True): ('Verdana-BoldItalic', ['verdanaz.ttf', 'Verdanaz.ttf']),
        },
    },
}


def _find_ttf_path(filenames):
    from django.conf import settings
    search_dirs = [
        os.path.join(os.path.dirname(__file__), 'fonts'),
        os.path.join(settings.BASE_DIR, 'apps', 'reports', 'fonts'),
        os.path.join(settings.BASE_DIR, 'static', 'fonts'),
        'C:/Windows/Fonts',
        '/usr/share/fonts/truetype/msttcorefonts',
        '/usr/share/fonts/truetype',
    ]
    for d in search_dirs:
        if not os.path.isdir(d):
            continue
        for fn in filenames:
            p = os.path.join(d, fn)
            if os.path.exists(p):
                return p
    return None


def resolve_pdf_font(font_family, bold=False, italic=False):
    """Returns a ReportLab-registered font name for (font_family, bold, italic)."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    meta = _FONT_META.get(font_family or 'Helvetica', _FONT_META['Helvetica'])
    variant = (bool(bold), bool(italic))
    ttf_info = meta['ttf'].get(variant)
    if ttf_info:
        rl_name, filenames = ttf_info
        if rl_name in pdfmetrics.getRegisteredFontNames():
            return rl_name
        ttf_path = _find_ttf_path(filenames)
        if ttf_path:
            try:
                pdfmetrics.registerFont(TTFont(rl_name, ttf_path))
                return rl_name
            except Exception:
                pass
    return meta['fallback'].get(variant, 'Helvetica')


def resolve_css_font(font_family):
    """Returns a safe CSS font-family stack for browser print views."""
    meta = _FONT_META.get(font_family or 'Helvetica', _FONT_META['Helvetica'])
    return meta['css']


# Specification table mapping logical key -> (family_attr, size_attr, bold_attr, italic_attr, default_family, default_size, default_bold, default_italic)
FONT_ELEMENT_SPECS = {
    'ref_date': ('font_name_ref_date', 'font_ref_date_pt', 'bold_ref_date', 'italic_ref_date', 'Helvetica', 8.5, True, False),
    'title': ('font_name_title', 'font_title_pt', 'bold_title', 'italic_title', 'Helvetica', 11.0, True, False),
    'dept': ('font_name_dept', 'font_dept_pt', 'bold_dept', 'italic_dept', 'Helvetica', 10.0, True, True),
    'subtitle': ('font_name_subtitle', 'font_subtitle_pt', 'bold_subtitle', 'italic_subtitle', 'Helvetica', 8.5, False, True),
    'intro': ('font_name_intro', 'font_intro_pt', 'bold_intro', 'italic_intro', 'Helvetica', 7.0, False, False),
    'section_title': ('font_name_section_title', 'font_section_title_pt', 'bold_section_title', 'italic_section_title', 'Helvetica', 10.0, True, False),
    'em_subtitle': ('font_name_em_subtitle', 'font_em_subtitle_pt', 'bold_em_subtitle', 'italic_em_subtitle', 'Helvetica', 8.5, False, True),
    'em_intro': ('font_name_em_intro', 'font_em_intro_pt', 'bold_em_intro', 'italic_em_intro', 'Helvetica', 7.0, False, False),
    'em_section_title': ('font_name_em_section_title', 'font_em_section_title_pt', 'bold_em_section_title', 'italic_em_section_title', 'Helvetica', 10.0, True, False),
    'notes_title': ('font_name_notes_title', 'font_notes_title_pt', 'bold_notes_title', 'italic_notes_title', 'Helvetica', 8.0, True, False),
    'notes_body': ('font_name_notes_body', 'font_notes_body_pt', 'bold_notes_body', 'italic_notes_body', 'Helvetica', 7.0, False, False),
    'copy_title': ('font_name_copy_title', 'font_copy_title_pt', 'bold_copy_title', 'italic_copy_title', 'Helvetica', 7.0, True, False),
    'copy_body': ('font_name_copy_body', 'font_copy_body_pt', 'bold_copy_body', 'italic_copy_body', 'Helvetica', 6.5, False, False),
    'sig_name': ('font_name_sig_name', 'font_sig_name_pt', 'bold_sig_name', 'italic_sig_name', 'Helvetica', 9.5, True, False),
    'sig_desig': ('font_name_sig_desig', 'font_sig_desig_pt', 'bold_sig_desig', 'italic_sig_desig', 'Helvetica', 8.0, True, True),
    'sig_dept': ('font_name_sig_dept', 'font_sig_dept_pt', 'bold_sig_dept', 'italic_sig_dept', 'Helvetica', 8.0, True, False),
    'brachy_header1': ('brachy_font_name_header1', 'brachy_font_header1_pt', 'brachy_bold_header1', 'brachy_italic_header1', 'Calibri', 12.5, True, False),
    'brachy_header2': ('brachy_font_name_header2', 'brachy_font_header2_pt', 'brachy_bold_header2', 'brachy_italic_header2', 'Calibri', 11.0, True, False),
    'brachy_header3': ('brachy_font_name_header3', 'brachy_font_header3_pt', 'brachy_bold_header3', 'brachy_italic_header3', 'Calibri', 11.0, True, False),
    'brachy_copy': ('brachy_font_name_copy', 'brachy_font_copy_pt', 'brachy_bold_copy', 'brachy_italic_copy', 'Calibri', 8.0, False, False),
    'brachy_sig': ('brachy_font_name_sig', 'brachy_font_sig_pt', 'brachy_bold_sig', 'brachy_italic_sig', 'Calibri', 10.0, True, False),
    'rtt_title': ('rtt_font_name_title', 'rtt_font_title_pt', 'rtt_bold_title', 'rtt_italic_title', 'Calibri', 13.0, True, False),
    'rtt_sub': ('rtt_font_name_sub', 'rtt_font_sub_pt', 'rtt_bold_sub', 'rtt_italic_sub', 'Calibri', 10.5, True, False),
}


def build_print_font_styles(config):
    """Builds CSS and ReportLab font specifications for all configurable printout text elements."""
    out = {}
    for key, (fam_attr, size_attr, bold_attr, ital_attr, def_fam, def_sz, def_b, def_i) in FONT_ELEMENT_SPECS.items():
        fam = getattr(config, fam_attr, def_fam) or def_fam
        if fam not in _FONT_META:
            fam = def_fam
        try:
            sz = float(getattr(config, size_attr, def_sz) or def_sz)
        except (TypeError, ValueError):
            sz = def_sz
        b = bool(getattr(config, bold_attr, def_b))
        i = bool(getattr(config, ital_attr, def_i))
        out[key] = {
            'family': fam,
            'css_family': resolve_css_font(fam),
            'pdf_font': resolve_pdf_font(fam, b, i),
            'size_pt': sz,
            'bold': b,
            'italic': i,
            'weight_css': '700' if b else '400',
            'style_css': 'italic' if i else 'normal',
        }
    return out


def scale_widths(raw_widths, target_total):
    """Scales column width weights proportionally to fit target_total exactly."""
    total = sum(raw_widths)
    if total <= 0:
        return raw_widths
    factor = target_total / total
    scaled = [round(w * factor, 2) for w in raw_widths]
    diff = round(target_total - sum(scaled), 2)
    if scaled:
        scaled[-1] = round(scaled[-1] + diff, 2)
    return scaled


def get_teletherapy_col_widths_pt(config, usable_width_pt):
    """Returns 10-column Teletherapy widths scaled to usable A4 width in pt."""
    raw = [
        float(getattr(config, 'col_width_date_pt', 39.0) or 39.0),
        float(getattr(config, 'col_width_shift_pt', 25.0) or 25.0),
        float(getattr(config, 'col_width_hospital_pt', 52.0) or 52.0),
        float(getattr(config, 'col_width_rt_pt', 31.0) or 31.0),
        float(getattr(config, 'col_width_patient_pt', 76.0) or 76.0),
        float(getattr(config, 'col_width_phone_pt', 47.0) or 47.0),
        float(getattr(config, 'col_width_diagnosis_pt', 62.0) or 62.0),
        float(getattr(config, 'col_width_star_pt', 22.0) or 22.0),
        float(getattr(config, 'col_width_consultant_pt', 56.0) or 56.0),
        float(getattr(config, 'col_width_jr_pt', 71.5) or 71.5),
    ]
    return scale_widths(raw, usable_width_pt)


def get_emergency_col_widths_pt(config, usable_width_pt):
    """Returns 7-column Emergency widths scaled to usable A4 width in pt."""
    raw = [
        float(getattr(config, 'col_width_date_pt', 39.0) or 39.0) + 5.0,
        float(getattr(config, 'col_width_hospital_pt', 52.0) or 52.0),
        float(getattr(config, 'col_width_patient_pt', 76.0) or 76.0) + 2.0,
        float(getattr(config, 'col_width_diagnosis_pt', 62.0) or 62.0) + 4.0,
        float(getattr(config, 'col_width_consultant_pt', 56.0) or 56.0) + 4.0,
        float(getattr(config, 'col_width_machine_pt', 82.0) or 82.0),
        float(getattr(config, 'col_width_jr_pt', 71.5) or 71.5) + 28.0,
    ]
    return scale_widths(raw, usable_width_pt)


def apply_post_to_print_config(config, post_data):
    """
    Overlays posted form values onto a PrintTemplateConfig instance (saved or transient).
    Only modifies fields explicitly present in post_data, preserving backward compatibility.
    """
    from apps.reports.views import resolve_signing_authority

    str_fields = [
        'ref_code_prefix', 'header_line_1', 'header_line_2', 'header_line_3',
        'emergency_header_line_3', 'intro_paragraph', 'table_section_title',
        'emergency_intro_paragraph', 'emergency_table_title',
        'note_paragraph_1', 'note_paragraph_2', 'copy_to_recipients',
        'default_designation', 'department_signature_line',
        'brachy_ot_header_line_1', 'brachy_ot_header_line_2', 'brachy_ot_header_line_3',
        'brachy_ot_copy_to', 'brachy_ot_default_designation', 'brachy_ot_department_line',
        'rtt_stats_header_line_3', 'table_date_format',
    ]
    for f in str_fields:
        if f in post_data and post_data.get(f) is not None:
            setattr(config, f, post_data.get(f).strip())

    if 'default_signing_authority' in post_data and post_data.get('default_signing_authority') is not None:
        config.default_signing_authority = resolve_signing_authority(post_data.get('default_signing_authority').strip())
    if 'brachy_ot_default_signing_authority' in post_data and post_data.get('brachy_ot_default_signing_authority') is not None:
        config.brachy_ot_default_signing_authority = resolve_signing_authority(post_data.get('brachy_ot_default_signing_authority').strip())

    float_fields = [
        ('page_margin_cm', 0.5, 5.0),
        ('page_margin_bottom_cm', 0.5, 5.0),
        ('page_margin_left_cm', 0.5, 5.0),
        ('page_margin_right_cm', 0.5, 5.0),
        ('brachy_margin_tb_cm', 0.2, 4.0),
        ('brachy_margin_lr_cm', 0.2, 4.0),
        ('rtt_margin_cm', 0.5, 4.0),
        ('row_vertical_padding_pt', 0.5, 8.0),
        ('cell_horizontal_padding_pt', 0.5, 8.0),
        ('footer_bottom_cm', 0.5, 3.5),
        ('font_title_pt', 6.0, 24.0),
        ('leading_title_pt', 6.0, 28.0),
        ('font_dept_pt', 6.0, 20.0),
        ('leading_dept_pt', 6.0, 24.0),
        ('font_subtitle_pt', 5.0, 18.0),
        ('leading_subtitle_pt', 5.0, 22.0),
        ('font_ref_date_pt', 5.0, 16.0),
        ('leading_ref_date_pt', 5.0, 20.0),
        ('font_machine_box_pt', 6.0, 18.0),
        ('leading_machine_box_pt', 6.0, 22.0),
        ('font_intro_pt', 5.0, 14.0),
        ('leading_intro_pt', 5.0, 18.0),
        ('font_section_title_pt', 6.0, 18.0),
        ('leading_section_title_pt', 6.0, 22.0),
        ('font_table_header_pt', 5.0, 14.0),
        ('leading_table_header_pt', 5.0, 18.0),
        ('font_table_body_pt', 5.0, 14.0),
        ('leading_table_body_pt', 5.0, 18.0),
        ('font_notes_title_pt', 5.0, 14.0),
        ('font_notes_body_pt', 5.0, 14.0),
        ('leading_notes_pt', 5.0, 18.0),
        ('font_copy_title_pt', 5.0, 14.0),
        ('font_copy_body_pt', 5.0, 14.0),
        ('leading_copy_pt', 5.0, 18.0),
        ('font_sig_name_pt', 6.0, 16.0),
        ('font_sig_desig_pt', 5.0, 14.0),
        ('font_sig_dept_pt', 5.0, 14.0),
        ('font_footer_pt', 5.0, 12.0),
        ('font_em_subtitle_pt', 5.0, 18.0),
        ('font_em_intro_pt', 5.0, 14.0),
        ('font_em_section_title_pt', 6.0, 18.0),
        ('brachy_font_header1_pt', 7.0, 20.0),
        ('brachy_font_header2_pt', 6.0, 18.0),
        ('brachy_font_header3_pt', 6.0, 18.0),
        ('brachy_font_th_pt', 5.0, 14.0),
        ('brachy_font_td_pt', 5.0, 14.0),
        ('brachy_font_copy_pt', 5.0, 14.0),
        ('brachy_font_sig_pt', 6.0, 16.0),
        ('rtt_font_title_pt', 7.0, 20.0),
        ('rtt_font_sub_pt', 6.0, 16.0),
        ('rtt_font_body_pt', 5.0, 14.0),
        ('col_width_date_pt', 22.0, 100.0),
        ('col_width_shift_pt', 16.0, 70.0),
        ('col_width_hospital_pt', 30.0, 120.0),
        ('col_width_rt_pt', 18.0, 80.0),
        ('col_width_patient_pt', 40.0, 160.0),
        ('col_width_phone_pt', 30.0, 110.0),
        ('col_width_diagnosis_pt', 35.0, 160.0),
        ('col_width_star_pt', 14.0, 50.0),
        ('col_width_consultant_pt', 30.0, 140.0),
        ('col_width_jr_pt', 35.0, 140.0),
        ('col_width_machine_pt', 40.0, 140.0),
    ]
    for f, min_v, max_v in float_fields:
        if f in post_data and str(post_data.get(f, '')).strip() != '':
            try:
                val = float(post_data.get(f))
                val = max(min_v, min(max_v, val))
                setattr(config, f, val)
            except (ValueError, TypeError):
                pass

    int_fields = [
        ('col_max_chars_patient', 6, 45),
        ('col_max_chars_diagnosis', 6, 45),
        ('col_max_chars_consultant', 6, 40),
        ('col_max_chars_jr', 6, 40),
    ]
    for f, min_v, max_v in int_fields:
        if f in post_data and str(post_data.get(f, '')).strip() != '':
            try:
                val = int(float(post_data.get(f)))
                val = max(min_v, min(max_v, val))
                setattr(config, f, val)
            except (ValueError, TypeError):
                pass

    # Apply per-element font family, bold, and italic flags from FONT_ELEMENT_SPECS
    for _k, (fam_attr, _sz_attr, bold_attr, ital_attr, _df, _ds, _db, _di) in FONT_ELEMENT_SPECS.items():
        if fam_attr in post_data and post_data.get(fam_attr) in _FONT_META:
            setattr(config, fam_attr, post_data.get(fam_attr))
        for b_attr in (bold_attr, ital_attr):
            if b_attr in post_data:
                raw_b = str(post_data.get(b_attr, '')).strip().lower()
                setattr(config, b_attr, raw_b in ('1', 'true', 'on', 'yes'))

    return config


def reset_print_config_defaults(config):
    """Restores institutional defaults for all PrintTemplateConfig fields."""
    from apps.core.models import PrintTemplateConfig
    for field in PrintTemplateConfig._meta.fields:
        if field.name in ('id', 'updated_at'):
            continue
        if hasattr(field, 'default') and field.default is not None and not callable(field.default):
            setattr(config, field.name, field.default)
    return config


def generate_brachy_ot_pdf(target_date_formatted, header_line_1, header_line_2, header_line_3, copy_to_text, signing_authority, designation, department_line, rows, config):
    """Generates official 2x Half-A4 Brachytherapy OT List PDF matching config settings."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from apps.reports.views import ensure_calibri_registered

    tbl_font, tbl_font_bold = ensure_calibri_registered()
    buf = io.BytesIO()
    margin_tb = (float(getattr(config, 'brachy_margin_tb_cm', 0.6) or 0.6)) * cm
    margin_lr = (float(getattr(config, 'brachy_margin_lr_cm', 1.0) or 1.0)) * cm
    usable_w = A4[0] - (2.0 * margin_lr)

    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=margin_lr, rightMargin=margin_lr,
        topMargin=margin_tb, bottomMargin=margin_tb,
    )

    styles = getSampleStyleSheet()
    f = build_print_font_styles(config)
    h1_pt = f['brachy_header1']['size_pt']
    h2_pt = f['brachy_header2']['size_pt']
    h3_pt = f['brachy_header3']['size_pt']
    th_pt = float(getattr(config, 'brachy_font_th_pt', 8.5) or 8.5)
    td_pt = float(getattr(config, 'brachy_font_td_pt', 9.0) or 9.0)
    copy_pt = f['brachy_copy']['size_pt']
    sig_pt = f['brachy_sig']['size_pt']
    v_pad = float(getattr(config, 'row_vertical_padding_pt', 2.0) or 2.0)
    h_pad = float(getattr(config, 'cell_horizontal_padding_pt', 2.5) or 2.5)

    h1_style = ParagraphStyle('BOT_H1', parent=styles['Normal'], fontName=f['brachy_header1']['pdf_font'], fontSize=h1_pt, leading=h1_pt + 2, alignment=1)
    h2_style = ParagraphStyle('BOT_H2', parent=styles['Normal'], fontName=f['brachy_header2']['pdf_font'], fontSize=h2_pt, leading=h2_pt + 2, alignment=1)
    h3_style = ParagraphStyle('BOT_H3', parent=styles['Normal'], fontName=f['brachy_header3']['pdf_font'], fontSize=h3_pt, leading=h3_pt + 2, alignment=1)
    th_style = ParagraphStyle('BOT_TH', parent=styles['Normal'], fontName=tbl_font_bold, fontSize=th_pt, leading=th_pt + 2, alignment=1)
    td_style = ParagraphStyle('BOT_TD', parent=styles['Normal'], fontName=tbl_font, fontSize=td_pt, leading=td_pt + 2, alignment=0)
    td_center = ParagraphStyle('BOT_TDC', parent=td_style, alignment=1)
    copy_title_st = ParagraphStyle('BOT_CT', parent=styles['Normal'], fontName=resolve_pdf_font(f['brachy_copy']['family'], True, f['brachy_copy']['italic']), fontSize=copy_pt + 0.5, leading=copy_pt + 2)
    copy_body_st = ParagraphStyle('BOT_CB', parent=styles['Normal'], fontName=f['brachy_copy']['pdf_font'], fontSize=copy_pt, leading=copy_pt + 2)
    sig_name_st = ParagraphStyle('BOT_SN', parent=styles['Normal'], fontName=f['brachy_sig']['pdf_font'], fontSize=sig_pt, leading=sig_pt + 2, alignment=1)
    sig_desig_st = ParagraphStyle('BOT_SD', parent=styles['Normal'], fontName=f['brachy_sig']['pdf_font'], fontSize=max(6.0, sig_pt - 1.5), leading=sig_pt, alignment=1)
    sig_dept_st = ParagraphStyle('BOT_SDP', parent=styles['Normal'], fontName=resolve_pdf_font(f['brachy_sig']['family'], False, f['brachy_sig']['italic']), fontSize=max(6.0, sig_pt - 2.0), leading=sig_pt, alignment=1)
    cut_style = ParagraphStyle('BOT_CUT', parent=styles['Normal'], fontName=tbl_font_bold, fontSize=8.0, leading=10, alignment=1, textColor=colors.HexColor('#64748b'))

    col_w = scale_widths([26, 95, 76, 112, 112, 64, 72], usable_w)

    def build_half_sheet():
        items = [
            Paragraph((header_line_1 or '').upper(), h1_style),
            Paragraph((header_line_2 or '').upper(), h2_style),
            Paragraph(f"<u>{(header_line_3 or '').upper()}</u>", h3_style),
            Spacer(1, 5),
        ]

        tbl_rows = [[
            Paragraph('SL. NO', th_style),
            Paragraph('NAME', th_style),
            Paragraph('IP NO', th_style),
            Paragraph('DIAGNOSIS', th_style),
            Paragraph('PROCEDURE', th_style),
            Paragraph('ANAESTHESIA', th_style),
            Paragraph('CONSULTANT', th_style),
        ]]
        if rows:
            for r in rows:
                tbl_rows.append([
                    Paragraph(str(r['sl_no']), td_center),
                    Paragraph(str(r['name']).upper(), td_style),
                    Paragraph(str(r['ip_no']), td_center),
                    Paragraph(str(r['diagnosis']).upper(), td_style),
                    Paragraph(str(r['procedure']).upper(), td_center),
                    Paragraph(str(r['anesthesia']).upper(), td_center),
                    Paragraph(str(r['consultant']).upper(), td_center),
                ])
        else:
            tbl_rows.append([Paragraph("No Brachytherapy OT procedures scheduled for this date.", td_center), '', '', '', '', '', ''])

        tbl = Table(tbl_rows, colWidths=col_w)
        ts = [
            ('BOX', (0, 0), (-1, -1), 1.2, colors.black),
            ('INNERGRID', (0, 0), (-1, -1), 0.7, colors.black),
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f8fafc')),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 0), (-1, -1), v_pad),
            ('BOTTOMPADDING', (0, 0), (-1, -1), v_pad),
            ('LEFTPADDING', (0, 0), (-1, -1), h_pad),
            ('RIGHTPADDING', (0, 0), (-1, -1), h_pad),
        ]
        if not rows:
            ts.append(('SPAN', (0, 1), (-1, 1)))
            ts.append(('TOPPADDING', (0, 1), (-1, 1), 12))
            ts.append(('BOTTOMPADDING', (0, 1), (-1, 1), 12))
        tbl.setStyle(TableStyle(ts))
        items.append(tbl)
        items.append(Spacer(1, 10))

        copy_lines = [Paragraph('<b>COPY TO</b>', copy_title_st)]
        for ln in (copy_to_text or '').splitlines():
            if ln.strip():
                copy_lines.append(Paragraph(ln.strip(), copy_body_st))

        sig_lines = [
            Spacer(1, 16),
            Paragraph(signing_authority or '', sig_name_st),
            Paragraph(designation or '', sig_desig_st),
            Paragraph(department_line or '', sig_dept_st),
        ]
        foot_tbl = Table([[copy_lines, sig_lines]], colWidths=[usable_w * 0.58, usable_w * 0.42])
        foot_tbl.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ]))
        items.append(foot_tbl)
        return items

    story = []
    story.extend(build_half_sheet())
    story.append(Spacer(1, 22))
    story.append(Paragraph("------------------------------------------  ✂  TEAR / CUT ALONG LINE  ✂  ------------------------------------------", cut_style))
    story.append(Spacer(1, 22))
    story.extend(build_half_sheet())

    doc.build(story)
    return buf.getvalue()


def generate_sample_preview_pdf(template_name, config):
    """Generates a Sample Preview PDF for any template type ('regular', 'emergency', 'brachy', 'rtt_stats')."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    from apps.reports.views import (
        ensure_calibri_registered,
        generate_emergency_sheet_pdf,
        generate_technician_sheet_pdf,
        resolve_signing_authority,
    )

    now_dt = datetime.now()
    today = date.today()
    date_fmt = getattr(config, 'table_date_format', '%d.%m.%y') or '%d.%m.%y'

    if template_name == 'regular':
        m_sample = SimpleNamespace(id=1, name='ELEKTA - LA1')
        sample_schedules = [
            SimpleNamespace(
                date_of_start=date(2026, 12, 28),
                shift=SimpleNamespace(name='I'),
                patient=SimpleNamespace(
                    mr_no='20250016982', rt_no='4694',
                    pt_name='VENKATARATHNAMMA M', phone_no='9845012345',
                    diagnosis='CA R LATERAL BORDER OF TONGUE STAGE IVA',
                    primary_consultant=SimpleNamespace(name='Dr. Bindhu Joseph'),
                ),
                special_technique=SimpleNamespace(name='VMAT'),
                jr_resident='DR SUMAN',
            ),
            SimpleNamespace(
                date_of_start=date(2026, 12, 28),
                shift=SimpleNamespace(name='II'),
                patient=SimpleNamespace(
                    mr_no='20250020525', rt_no='4949',
                    pt_name='THIMMAIAH GOWDA', phone_no='9611204784',
                    diagnosis='CA SUPRAGLOTTIS',
                    primary_consultant=SimpleNamespace(name='Dr. Govardhan'),
                ),
                special_technique=None,
                jr_resident='DR SAHANA',
            ),
            SimpleNamespace(
                date_of_start=date(2026, 12, 29),
                shift=SimpleNamespace(name='I'),
                patient=SimpleNamespace(
                    mr_no='20250021110', rt_no='5012',
                    pt_name='SHIVARATHNAMMA', phone_no='9741197914',
                    diagnosis='RECURRENT CA GBS',
                    primary_consultant=SimpleNamespace(name='Dr. Tanvir'),
                ),
                special_technique=SimpleNamespace(name='SBRT'),
                jr_resident='DR PARAS',
            ),
        ]
        for s in sample_schedules:
            s.formatted_date = s.date_of_start.strftime(date_fmt)

        data = {
            'modality': 'Teletherapy',
            'start_date_formatted': '28/12/26',
            'end_date_formatted': '29/12/26',
            'today_str': today.strftime('%d-%m-%Y'),
            'now_time_str': now_dt.strftime('%H:%M'),
            'now_date_str': now_dt.strftime('%d %B %Y'),
            'config': config,
            'signing_authority': resolve_signing_authority(config.default_signing_authority),
            'designation': config.default_designation,
            'copy_to_list': [ln.strip() for ln in (config.copy_to_recipients or '').splitlines() if ln.strip()],
            'sheets': [{
                'machine': m_sample,
                'box_title': 'ELEKTA - LA1',
                'pages': [{
                    'page_num': 1, 'total_pages': 1, 'page_label': None,
                    'is_first': True, 'is_last': True, 'schedules': sample_schedules,
                }],
            }],
        }
        return generate_technician_sheet_pdf(data)

    if template_name == 'emergency':
        sample_schedules = [
            SimpleNamespace(
                intended_start_date=date(2026, 12, 28),
                machine=SimpleNamespace(name='ELEKTA - LA4'),
                patient=SimpleNamespace(
                    mr_no='20250016040', pt_name='KAVYASRI NARAYANA',
                    diagnosis='CA CERVIX STAGE IIIB',
                    primary_consultant=SimpleNamespace(name='Dr. Bindhu Joseph'),
                ),
                jr_resident='Dr. Shruti',
            ),
            SimpleNamespace(
                intended_start_date=date(2026, 12, 29),
                machine=SimpleNamespace(name='Varian - DBX'),
                patient=SimpleNamespace(
                    mr_no='20250023526', pt_name='NASEEMA BEGUM',
                    diagnosis='CA LUNG WITH SVCO',
                    primary_consultant=SimpleNamespace(name='Dr. Rashmi'),
                ),
                jr_resident='Dr. Shirali',
            ),
        ]
        data = {
            'modality': 'Teletherapy',
            'start_date_formatted': '28/12/26',
            'end_date_formatted': '29/12/26',
            'today_str': today.strftime('%d-%m-%Y'),
            'now_time_str': now_dt.strftime('%H:%M'),
            'now_date_str': now_dt.strftime('%d %B %Y'),
            'config': config,
            'signing_authority': resolve_signing_authority(config.default_signing_authority),
            'designation': config.default_designation,
            'copy_to_list': [ln.strip() for ln in (config.copy_to_recipients or '').splitlines() if ln.strip()],
            'sheets': [{
                'is_consolidated': True, 'machine': None, 'box_title': 'All Machines',
                'pages': [{
                    'page_num': 1, 'total_pages': 1, 'page_label': None,
                    'is_first': True, 'is_last': True, 'schedules': sample_schedules,
                }],
            }],
        }
        return generate_emergency_sheet_pdf(data)

    if template_name == 'brachy':
        t_date = today.strftime('%d/%m/%Y')
        h2 = (config.brachy_ot_header_line_2 or '').replace('{unit}', 'UNIT-III')
        h3 = (config.brachy_ot_header_line_3 or 'OT LIST AS ON {date}').replace('{date}', t_date)
        rows = [
            {
                'sl_no': 1, 'name': 'JAYAMMA', 'ip_no': '20250016982',
                'diagnosis': 'RECURRENT CA GBS', 'procedure': 'ISBT 3RD SESSION',
                'anesthesia': 'NOT REQUIRED', 'consultant': 'DR TANVIR',
            },
            {
                'sl_no': 2, 'name': 'SHIVARATHNAMMA', 'ip_no': '20250020111',
                'diagnosis': 'CA CERVIX IIB', 'procedure': 'ICBT 1ST SESSION',
                'anesthesia': 'SPINAL', 'consultant': 'DR NAVEEN',
            },
        ]
        return generate_brachy_ot_pdf(
            t_date, config.brachy_ot_header_line_1, h2, h3,
            config.brachy_ot_copy_to,
            resolve_signing_authority(config.brachy_ot_default_signing_authority),
            config.brachy_ot_default_designation,
            config.brachy_ot_department_line,
            rows, config,
        )

    # 'rtt_stats' Sample PDF
    font_reg, font_bold = ensure_calibri_registered()
    buf = io.BytesIO()
    m_cm = float(getattr(config, 'rtt_margin_cm', 1.4) or 1.4) * cm
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=m_cm, rightMargin=m_cm, topMargin=m_cm, bottomMargin=m_cm)
    styles = getSampleStyleSheet()

    f = build_print_font_styles(config)
    t_pt = f['rtt_title']['size_pt']
    s_pt = f['rtt_sub']['size_pt']
    b_pt = float(getattr(config, 'rtt_font_body_pt', 8.5) or 8.5)
    v_pad = float(getattr(config, 'row_vertical_padding_pt', 2.0) or 2.0)
    h_pad = float(getattr(config, 'cell_horizontal_padding_pt', 2.5) or 2.5)

    title_st = ParagraphStyle('RTT_T', parent=styles['Normal'], fontName=f['rtt_title']['pdf_font'], fontSize=t_pt, leading=t_pt + 3, alignment=1)
    sub_st = ParagraphStyle('RTT_S', parent=styles['Normal'], fontName=f['rtt_sub']['pdf_font'], fontSize=s_pt, leading=s_pt + 3, alignment=1)
    sec_st = ParagraphStyle('RTT_Sec', parent=styles['Normal'], fontName=font_bold, fontSize=b_pt + 1.5, leading=b_pt + 4, textColor=colors.HexColor('#003366'))
    cell_st = ParagraphStyle('RTT_C', parent=styles['Normal'], fontName=font_reg, fontSize=b_pt, leading=b_pt + 2.5)
    cell_b = ParagraphStyle('RTT_CB', parent=styles['Normal'], fontName=font_bold, fontSize=b_pt, leading=b_pt + 2.5)

    usable_w = A4[0] - 2.0 * m_cm
    elements = [
        Paragraph(config.header_line_1 or 'KIDWAI MEMORIAL INSTITUTE OF ONCOLOGY', title_st),
        Paragraph(config.header_line_2 or 'Department of Radiation Oncology', sub_st),
        Paragraph(getattr(config, 'rtt_stats_header_line_3', 'Daily Radiotherapy Machine Statistics Report (RTT Log)'), sub_st),
        Spacer(1, 12),
        Paragraph(f"{today.strftime(date_fmt)} | Machine: ELEKTA - LA1 | Total Treated: 62 | Status: Approved by Chief RTT", sec_st),
        Spacer(1, 5),
    ]
    shift_tbl = Table([
        [Paragraph('Shift', cell_b), Paragraph('Patients Treated (Incl. New Cases)', cell_b)],
        [Paragraph('Shift I', cell_st), Paragraph('24', cell_st)],
        [Paragraph('Shift II', cell_st), Paragraph('22', cell_st)],
        [Paragraph('Shift III', cell_st), Paragraph('16', cell_st)],
        [Paragraph('Total Treated', cell_b), Paragraph('62', cell_b)],
    ], colWidths=[usable_w * 0.45, usable_w * 0.30])
    shift_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e2e8f0')),
        ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#f8fafc')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('TOPPADDING', (0, 0), (-1, -1), v_pad),
        ('BOTTOMPADDING', (0, 0), (-1, -1), v_pad),
        ('LEFTPADDING', (0, 0), (-1, -1), h_pad),
        ('RIGHTPADDING', (0, 0), (-1, -1), h_pad),
    ]))
    elements.append(shift_tbl)
    elements.append(Spacer(1, 8))

    pt_tbl = Table([
        [Paragraph('Entry Type', cell_b), Paragraph('Slot Type', cell_b), Paragraph('MR No', cell_b), Paragraph('Patient Name', cell_b), Paragraph('Diagnosis', cell_b)],
        [Paragraph('New Start', cell_st), Paragraph('Regular', cell_st), Paragraph('20250016982', cell_st), Paragraph('VENKATARATHNAMMA', cell_st), Paragraph('CA TONGUE', cell_st)],
        [Paragraph('Ended Today', cell_st), Paragraph('-', cell_st), Paragraph('20250014111', cell_st), Paragraph('THIMMAIAH', cell_st), Paragraph('CA SUPRAGLOTTIS', cell_st)],
    ], colWidths=scale_widths([65, 55, 80, 120, 120], usable_w))
    pt_tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#e2e8f0')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#94a3b8')),
        ('TOPPADDING', (0, 0), (-1, -1), v_pad),
        ('BOTTOMPADDING', (0, 0), (-1, -1), v_pad),
        ('LEFTPADDING', (0, 0), (-1, -1), h_pad),
        ('RIGHTPADDING', (0, 0), (-1, -1), h_pad),
    ]))
    elements.append(pt_tbl)

    doc.build(elements)
    return buf.getvalue()
