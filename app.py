import os
import json
import math
import time
import tempfile
from typing import List, Literal
import streamlit as st
from pypdf import PdfReader
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

# --- Page Config ---
st.set_page_config(
    page_title="Eczacılık Mevzuatı Quiz - Ege Üniversitesi",
    page_icon="⚖️",
    layout="wide"
)

# --- Pydantic Schemas for Reliable JSON Output ---
class QuestionItem(BaseModel):
    question: str = Field(description="Türkçe çoktan seçmeli soru metni")
    options: List[str] = Field(description="Tam olarak 4 şık: A), B), C), D) formatında")
    correct_answer: str = Field(description="Doğru şıkkın tam metni (options listesindekiyle birebir aynı)")
    explanation: str = Field(description="Doğru cevabın detaylı hukuki açıklaması ve ilgili kanun/yönetmelik maddesi")
    difficulty: Literal["Kolay", "Orta", "Zor"] = Field(description="Sorunun zorluk seviyesi")
    source: str = Field(description="Dayanak kaynak veya kanun numarası")

class QuizBatch(BaseModel):
    questions: List[QuestionItem]

# --- Default Trusted Turkish Pharmacy Legislation Sources ---
DEFAULT_TRUSTED_SOURCES = {
    "6197 Sayılı Eczacılar ve Eczaneler Hakkında Kanun": "https://www.mevzuat.gov.tr/mevzuat?MevzuatNo=6197&MevzuatTur=1&MevzuatTertip=3",
    "Eczacılar ve Eczaneler Hakkında Yönetmelik": "https://www.mevzuat.gov.tr/",
    "1262 Sayılı İspençiyari ve Tıbbi Müstahzarlar Kanunu": "https://www.mevzuat.gov.tr/mevzuat?MevzuatNo=1262&MevzuatTur=1&MevzuatTertip=3",
    "6308 Sayılı Kanun (6197 Değişiklikleri / Nüfus Kriteri)": "https://www.resmigazete.gov.tr/",
    "T.C. Mevzuat Bilgi Sistemi (mevzuat.gov.tr)": "https://www.mevzuat.gov.tr/",
    "TİTCK (Türkiye İlaç ve Tıbbi Cihaz Kurumu)": "https://www.titck.gov.tr/",
    "TEB (Türk Eczacıları Birliği - 6643 Sayılı Kanun)": "https://www.teb.org.tr/",
    "T.C. Resmî Gazete": "https://www.resmigazete.gov.tr/",
    "SUT (Sağlık Uygulama Tebliği - SGK)": "https://www.sgk.gov.tr/"
}

AUDIO_EXTENSIONS = ["mp3", "wav", "m4a", "ogg", "aac", "webm"]

# --- Session State Initialization ---
if "questions" not in st.session_state:
    st.session_state.questions = []
if "user_answers" not in st.session_state:
    st.session_state.user_answers = {}
if "sources_catalog" not in st.session_state:
    st.session_state.sources_catalog = dict(DEFAULT_TRUSTED_SOURCES)
if "selected_sources" not in st.session_state:
    st.session_state.selected_sources = [
        "6197 Sayılı Eczacılar ve Eczaneler Hakkında Kanun",
        "1262 Sayılı İspençiyari ve Tıbbi Müstahzarlar Kanunu",
        "Eczacılar ve Eczaneler Hakkında Yönetmelik",
        "TEB (Türk Eczacıları Birliği - 6643 Sayılı Kanun)"
    ]

# --- Helper Functions ---
def extract_text_and_scanned_pdfs(uploaded_pdfs):
    """Extracts text from digital PDFs and separates scanned/CamScanner PDFs for multimodal upload."""
    text_chunks = []
    scanned_pdfs = []

    for pdf_file in uploaded_pdfs:
        try:
            pdf_file.seek(0)
            reader = PdfReader(pdf_file)
            file_text = []
            for page_num, page in enumerate(reader.pages):
                txt = page.extract_text()
                if txt and txt.strip():
                    file_text.append(f"[Sayfa {page_num + 1}] {txt.strip()}")

            joined = "\n".join(file_text)
            if len(joined.strip()) < max(80, len(reader.pages) * 25):
                scanned_pdfs.append(pdf_file)
            else:
                text_chunks.append(f"--- Dosya: {pdf_file.name} ---\n{joined}")
        except Exception:
            scanned_pdfs.append(pdf_file)

    return "\n\n".join(text_chunks), scanned_pdfs

def wait_until_active(client, file_ref, status_placeholder, timeout_sec=900):
    elapsed = 0
    while getattr(file_ref, "state", None) and str(getattr(file_ref.state, "name", file_ref.state)).upper() == "PROCESSING":
        if elapsed >= timeout_sec:
            break
        status_placeholder.caption(f"Dosya işleniyor (`{file_ref.name}`)... {elapsed}s")
        time.sleep(3)
        elapsed += 3
        file_ref = client.files.get(name=file_ref.name)
    return file_ref

def upload_media_to_gemini(client, uploaded_files, local_audio_path="", label_prefix="mevzuat"):
    """Uploads large PDFs (CamScanner), audio files, or an optional local audio file to Gemini Files API."""
    uploaded_refs = []
    temp_paths = []
    status_placeholder = st.empty()

    for idx, f in enumerate(uploaded_files):
        f.seek(0)
        suffix = os.path.splitext(f.name)[1] or ".bin"
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix, prefix=f"{label_prefix}_{idx}_") as tmp:
            tmp.write(f.read())
            tmp_path = tmp.name
            temp_paths.append(tmp_path)

        status_placeholder.caption(f"Yükleniyor: `{f.name}`")
        file_ref = client.files.upload(file=tmp_path)
        file_ref = wait_until_active(client, file_ref, status_placeholder, timeout_sec=900)
        uploaded_refs.append(file_ref)

    clean_local_path = (local_audio_path or "").strip()
    if clean_local_path and os.path.exists(clean_local_path):
        status_placeholder.caption(f"Yerel ses dosyası yükleniyor: `{os.path.basename(clean_local_path)}`")
        file_ref = client.files.upload(file=clean_local_path)
        file_ref = wait_until_active(client, file_ref, status_placeholder, timeout_sec=900)
        uploaded_refs.append(file_ref)

    status_placeholder.empty()
    return uploaded_refs, temp_paths

def cleanup_files(client, file_refs, temp_paths):
    for ref in file_refs:
        try:
            client.files.delete(name=ref.name)
        except Exception:
            pass
    for path in temp_paths:
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

def generate_quiz_batch(
    client,
    model_name,
    content_text,
    media_refs,
    num_q,
    difficulty,
    selected_sources,
    exam_mode,
    audio_emphasis
):
    sources_str = ", ".join(selected_sources) if selected_sources else "Genel Türk Eczacılık Mevzuatı"

    diff_instruction = (
        "Kolay, Orta ve Zor seviyelerden dengeli bir karışım (Karışık) oluştur."
        if difficulty == "Karışık"
        else f"Tüm sorular '{difficulty}' zorluk seviyesinde olsun."
    )

    mode_instruction = (
        "Sorular Ege Üniversitesi Eczacılık Fakültesi Mevzuat ve Sağlık Hukuku sınav tarzında, "
        "kanun maddeleri, süreler (gün/yıl), cezai yaptırımlar, mesul müdürlük, ruhsatlandırma, "
        "nüfusa göre eczane açma kriterleri ve istisnai durumları sorgulayan analitik sorular olsun."
        if exam_mode
        else "Standart pratik yapmaya uygun, açık ve net kavramsal sorular olsun."
    )

    audio_instruction = (
        "Yüklenen ses kaydında hocanın özellikle vurguladığı, tekrarladığı, 'sınavda çıkar/dikkat' dediği kanun maddeleri, "
        "istisnalar ve süreler ÖNCELİKLİ olarak sorulara dönüştürülsün."
        if audio_emphasis
        else "Ses kaydı ve PDF/kaynak içeriklerini birlikte dengeli kullan."
    )

    prompt = f"""
Sen Türkiye'de Eczacılık Fakültesi öğrencileri için uzman bir 'Eczacılık Mevzuatı ve Sağlık Hukuku' profesörüsün.
Eklenen ses kayıtları, taranmış (CamScanner) PDF'ler, metin notları ve seçilen resmi kaynaklara dayanarak
TAM OLARAK {num_q} adet Türkçe çoktan seçmeli (MCQ) soru üret.

Kurallar:
1. Zorluk Seviyesi: {diff_instruction}
2. Sınav Stili: {mode_instruction}
3. Ses Kaydı Önceliği: {audio_instruction}
4. Öncelikli Resmi Kaynaklar (Mevzuat): {sources_str}
5. Her sorunun tam olarak 4 şıkkı olsun ('A) ...', 'B) ...', 'C) ...', 'D) ...').
6. 'correct_answer' alanı 'options' listesindeki doğru şıkkın metniyle BİREBİR aynı olmalıdır.
7. 'explanation' kısmında cevabın neden doğru olduğunu ilgili kanun/yönetmelik maddesine (örneğin 6197 sayılı Kanun m. 5 gibi) atıf yaparak net biçimde açıkla.

Metin / PDF Notları:
{content_text[:50000] if content_text else "Metin çıkarılamadı; ekteki ses ve taranmış PDF dosyalarını esas al."}
"""

    contents = [prompt]
    if media_refs:
        contents.extend(media_refs)

    response = client.models.generate_content(
        model=model_name,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=QuizBatch,
            temperature=0.4
        )
    )

    data = json.loads(response.text)
    return data.get("questions", [])

# --- Sidebar Settings ---
with st.sidebar:
    st.header("⚙️ Sınav ve Model Ayarları")

    default_key = os.getenv("GEMINI_API_KEY", "")
    if "GEMINI_API_KEY" in st.secrets:
        default_key = st.secrets["GEMINI_API_KEY"]
    api_key = st.text_input(
        "Gemini API Anahtarı",
        value=default_key,
        type="password",
        help="Google AI Studio üzerinden alınan API anahtarını girin."
    )

    model_options = [
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash-lite",
        "gemini-2.5-flash",
        "gemini-2.0-flash",
        "Manuel (Özel Model)"
    ]
    selected_model_option = st.selectbox(
        "Gemini Modeli",
        options=model_options,
        index=0
    )

    if selected_model_option == "Manuel (Özel Model)":
        model_name = st.text_input(
            "Özel Model Adı",
            value="gemini-3.5-flash-lite",
            help="Hesabınızda tanımlı tam model adını yazın."
        ).strip()
    else:
        model_name = selected_model_option
        custom_override = st.text_input(
            "İsteğe Bağlı Model Geçersiz Kılma",
            value="",
            placeholder="Örn: gemini-3.5-flash-lite"
        ).strip()
        if custom_override:
            model_name = custom_override

    st.caption(f"Aktif model: `{model_name}`")

    st.divider()

    difficulty = st.selectbox(
        "Zorluk Seviyesi",
        options=["Kolay", "Orta", "Zor", "Karışık"],
        index=3
    )

    total_questions = st.slider(
        "Soru Sayısı (Maks. 40)",
        min_value=5,
        max_value=40,
        value=15,
        step=5
    )

    exam_mode = st.checkbox("Ege Üniversitesi Sınav Simülasyonu", value=True)
    audio_emphasis = st.checkbox("Ses Kaydında Hoca Vurgularına Öncelik Ver", value=True)

    local_audio_path = st.text_input(
        "Yerel Ses Dosyası Yolu (İsteğe Bağlı)",
        value="",
        placeholder=r"C:\Users\ali\Desktop\mevzuat_ders.m4a",
        help="Çok büyük (1 saat+) kayıtlar için yerel Windows dosya yolunu girebilirsiniz."
    )

    st.divider()

    catalog_keys = list(st.session_state.sources_catalog.keys())
    valid_defaults = [s for s in st.session_state.selected_sources if s in catalog_keys]

    selected_sources = st.multiselect(
        "Soru Üretiminde Kullanılacak Kaynaklar",
        options=catalog_keys,
        default=valid_defaults
    )
    st.session_state.selected_sources = selected_sources

# --- Main UI ---
st.title("⚖️ Eczacılık Mevzuatı ve Sağlık Hukuku Quiz")
st.caption("CamScanner PDF, büyük ses kayıtları (1 saat+) ve resmi mevzuat kaynakları destekli çoktan seçmeli test uygulaması.")

# Source Manager
with st.expander("📚 Kaynak Yöneticisi (Görünür Kaynakları Seç, Ekle veya Sil)"):
    col_add1, col_add2, col_add3 = st.columns([2, 2, 1])
    with col_add1:
        new_source_name = st.text_input("Yeni Kaynak Adı", placeholder="Örn: Ege Eczacılık Mevzuat Notları")
    with col_add2:
        new_source_url = st.text_input("Kaynak URL (İsteğe Bağlı)", placeholder="https://...")
    with col_add3:
        st.write("")
        st.write("")
        if st.button("➕ Ekle", use_container_width=True):
            name_clean = new_source_name.strip()
            url_clean = new_source_url.strip() or "https://www.mevzuat.gov.tr/"
            if name_clean:
                st.session_state.sources_catalog[name_clean] = url_clean
                if name_clean not in st.session_state.selected_sources:
                    st.session_state.selected_sources.append(name_clean)
                st.rerun()
            else:
                st.warning("Lütfen bir kaynak adı girin.")

    st.divider()

    if st.session_state.sources_catalog:
        for src_name, src_url in list(st.session_state.sources_catalog.items()):
            c1, c2 = st.columns([6, 1])
            with c1:
                is_checked = src_name in st.session_state.selected_sources
                toggle = st.checkbox(f"[{src_name}]({src_url})", value=is_checked, key=f"src_chk_{src_name}")
                if toggle and src_name not in st.session_state.selected_sources:
                    st.session_state.selected_sources.append(src_name)
                elif not toggle and src_name in st.session_state.selected_sources:
                    st.session_state.selected_sources.remove(src_name)
            with c2:
                if st.button("🗑️", key=f"del_src_{src_name}", help="Bu kaynağı listeden kaldır"):
                    del st.session_state.sources_catalog[src_name]
                    if src_name in st.session_state.selected_sources:
                        st.session_state.selected_sources.remove(src_name)
                    st.rerun()
    else:
        st.info("Liste boş. Yeni kaynak ekleyebilir veya varsayılan listeyi geri yükleyebilirsiniz.")

    if st.button("🔄 Varsayılan Kaynakları Geri Yükle"):
        st.session_state.sources_catalog = dict(DEFAULT_TRUSTED_SOURCES)
        st.session_state.selected_sources = list(DEFAULT_TRUSTED_SOURCES.keys())[:4]
        st.rerun()

# File Uploaders: PDFs (Digital + CamScanner) & Large Audio Files
col_pdf, col_audio = st.columns(2)
with col_pdf:
    uploaded_pdfs = st.file_uploader(
        "PDF Dosyaları (Dijital veya CamScanner - Maks. 500 MB/dosya)",
        type=["pdf"],
        accept_multiple_files=True
    )
with col_audio:
    uploaded_audios = st.file_uploader(
        "Ders Ses Kayıtları (MP3, WAV, M4A, OGG, AAC, WEBM - Maks. 500 MB/dosya)",
        type=AUDIO_EXTENSIONS,
        accept_multiple_files=True
    )

if st.button("🚀 Soruları Oluştur", type="primary", use_container_width=True):
    has_local_audio = bool(local_audio_path.strip() and os.path.exists(local_audio_path.strip()))
    if not api_key:
        st.error("Lütfen sol menüden geçerli bir Gemini API Anahtarı girin.")
    elif not model_name:
        st.error("Lütfen geçerli bir model adı belirtin.")
    elif not uploaded_pdfs and not uploaded_audios and not has_local_audio and not st.session_state.selected_sources:
        st.error("Lütfen PDF, ses kaydı yükleyin veya en az bir resmi kaynak seçin.")
    else:
        client = genai.Client(api_key=api_key)
        content_text = ""
        media_refs = []
        temp_paths = []

        try:
            scanned_pdfs = []
            if uploaded_pdfs:
                with st.spinner("PDF dosyaları analiz ediliyor (metin ve CamScanner kontrolü)..."):
                    content_text, scanned_pdfs = extract_text_and_scanned_pdfs(uploaded_pdfs)

            files_to_upload = []
            if scanned_pdfs:
                st.info(f"{len(scanned_pdfs)} adet taranmış/CamScanner PDF görsel analiz için yükleniyor.")
                files_to_upload.extend(scanned_pdfs)
            if uploaded_audios:
                st.info(f"{len(uploaded_audios)} adet ses kaydı işlenmek üzere yükleniyor...")
                files_to_upload.extend(uploaded_audios)

            if files_to_upload or has_local_audio:
                with st.spinner("Büyük dosyalar Gemini Files API'ye yükleniyor ve işleniyor..."):
                    media_refs, temp_paths = upload_media_to_gemini(
                        client,
                        files_to_upload,
                        local_audio_path=local_audio_path,
                        label_prefix="mevzuat"
                    )

            batch_size = 10
            num_batches = math.ceil(total_questions / batch_size)
            all_questions = []

            progress_bar = st.progress(0)
            status_text = st.empty()

            for b in range(num_batches):
                q_needed = min(batch_size, total_questions - len(all_questions))
                status_text.text(f"Sorular oluşturuluyor... (Bölüm {b + 1}/{num_batches}, {q_needed} soru)")

                batch_q = generate_quiz_batch(
                    client=client,
                    model_name=model_name,
                    content_text=content_text,
                    media_refs=media_refs,
                    num_q=q_needed,
                    difficulty=difficulty,
                    selected_sources=st.session_state.selected_sources,
                    exam_mode=exam_mode,
                    audio_emphasis=audio_emphasis
                )
                all_questions.extend(batch_q)
                progress_bar.progress((b + 1) / num_batches)

            st.session_state.questions = all_questions
            st.session_state.user_answers = {}
            status_text.empty()
            progress_bar.empty()
            st.success(f"Toplam {len(all_questions)} adet soru başarıyla oluşturuldu!")

        except Exception as e:
            st.error(f"Soru üretilirken bir hata oluştu: {e}")
        finally:
            cleanup_files(client, media_refs, temp_paths)

# --- Display Questions with Instant Feedback ---
if st.session_state.questions:
    st.divider()

    answered_count = len(st.session_state.user_answers)
    correct_count = sum(
        1 for idx, ans in st.session_state.user_answers.items()
        if idx < len(st.session_state.questions) and ans == st.session_state.questions[idx]["correct_answer"]
    )

    score_col1, score_col2, score_col3 = st.columns(3)
    score_col1.metric("Toplam Soru", len(st.session_state.questions))
    score_col2.metric("Cevaplanan", answered_count)
    score_col3.metric("Doğru Sayısı", correct_count)

    st.divider()

    for idx, q in enumerate(st.session_state.questions):
        with st.container(border=True):
            st.markdown(f"**Soru {idx + 1}** `[{q.get('difficulty', 'Orta')}]` — *{q.get('source', 'Mevzuat')}*")
            st.write(q["question"])

            choice = st.radio(
                label=f"Soru {idx + 1} Seçenekleri",
                options=q["options"],
                index=None,
                key=f"q_{idx}",
                label_visibility="collapsed"
            )

            if choice is not None:
                st.session_state.user_answers[idx] = choice
                if choice == q["correct_answer"]:
                    st.success(f"✅ **Doğru!**\n\n**Açıklama:** {q['explanation']}")
                else:
                    st.error(
                        f"❌ **Yanlış!** Doğru cevap: **{q['correct_answer']}**\n\n"
                        f"**Açıklama:** {q['explanation']}"
                    )