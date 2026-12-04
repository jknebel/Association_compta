import os
import base64
import json
import io
import asyncio
import math
import hashlib
import re
try:
    import pymupdf as fitz
except ImportError:
    import fitz  # Fallback for older PyMuPDF versions
import operator
from typing import List, Optional, Dict, Any, Annotated
from datetime import datetime
import smtplib
from email.message import EmailMessage

from fastapi import FastAPI, File, UploadFile, Form, HTTPException, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# Firebase Admin (Server Side)
import firebase_admin
from firebase_admin import credentials, firestore, auth as firebase_auth
from google.cloud.firestore_v1.base_query import FieldFilter

# LangChain / LangGraph
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.messages import SystemMessage, HumanMessage, AIMessage
from langgraph.graph import StateGraph, END
from dotenv import load_dotenv
from prompt_and_error_security import (
    PROMPT_INJECTION_SYSTEM_GUARD,
    wrap_untrusted_data,
    sanitize_chat_history,
    build_safe_500_detail,
)
try:
    from ai_observability import (
        build_langsmith_callbacks,
        build_runnable_config,
        configure_langsmith_safely,
        emit_ai_metric,
        extract_token_usage,
    )
except ImportError:
    from backend.ai_observability import (
        build_langsmith_callbacks,
        build_runnable_config,
        configure_langsmith_safely,
        emit_ai_metric,
        extract_token_usage,
    )

# --- CONFIGURATION ---
load_dotenv()
configure_langsmith_safely()

# 1. Initialize Firebase Admin
# In production (Cloud Run/Heroku), use env vars or service account JSON.
# Locally, we might not have credentials, so we handle it gracefully.
try:
    if not firebase_admin._apps:
        # Option A: Local file
        # cred = credentials.Certificate("serviceAccountKey.json")
        
        # Option B: ADC (Application Default Credentials) - Best for Cloud Run
        cred = credentials.ApplicationDefault()
        firebase_admin.initialize_app(cred)
        
    db = firestore.client()
    print("✅ Firebase initialized successfully.")
except Exception as e:
    print(f"⚠️ Firebase initialization failed or skipped: {e}")
    print("   Running in 'No History' mode (Stateless).")
    db = None

app = FastAPI(title="AssoCompta AI Backend")

# Allow CORS for local dev and potential production domains
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:8080",
        "https://compta-ai.web.app",
        "https://compta-ai.firebaseapp.com",
        "https://compta-ai-v2.web.app",
        "https://compta-ai-v2.firebaseapp.com",
        "https://justificatifs-tdgl.web.app",
        "https://justificatifs-tdgl.firebaseapp.com",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- DATA MODELS ---

class Account(BaseModel):
    id: str
    code: str
    label: str
    type: str
    parentId: Optional[str] = None
    description: Optional[str] = None
    isMembership: bool = False
    iaContext: Optional[str] = None
    initialBalance: float = 0.0
    closingBalance: Optional[float] = None

class Transaction(BaseModel):
    id: str
    date: str
    description: str
    simplifiedDescription: Optional[str] = None
    amount: float
    fullRawText: Optional[str] = None
    runningBalance: Optional[float] = None
    notes: Optional[str] = None
    accountId: Optional[str] = None
    status: Optional[str] = "PENDING"
    detectedMemberName: Optional[str] = None
    receiptUrl: Optional[str] = None
    receiptFileName: Optional[str] = None

class TransactionList(BaseModel):
    transactions: List[Transaction]

class ClassifiedTransaction(Transaction):
    accountId: Optional[str] = Field(None, description="L'identifiant exact (champ 'ID' du PLAN COMPTABLE, ex: 'acc_123') du compte associé à la transaction. Laisser null si aucun compte ne convient.")
    accountChoiceReasoning: str = Field(description="Raisonnement détaillé pour le choix du compte de cette transaction précise (pourquoi ce compte et pas un autre ?)")

class ClassifiedTransactionList(BaseModel):
    thinking: str = Field(description="Réflexion globale avant de commencer la classification des transactions.")
    transactions: List[ClassifiedTransaction]

class ReceiptExtraction(BaseModel):
    amount: Optional[float] = None
    content: Optional[str] = None
    date: Optional[str] = None
    isRefund: bool = False
class AnalyzeReceiptRequest(BaseModel):
    base64Data: str
    mimeType: str

class AnalyzeReceiptResponse(BaseModel):
    date: Optional[str] = None
    amount: Optional[float] = None
    merchantName: Optional[str] = None

class ChatMessage(BaseModel):
    role: str
    text: str

class ChatContext(BaseModel):
    transactions: List[Transaction]
    accounts: List[Account]

class ChatRequest(BaseModel):
    history: List[ChatMessage]
    context: ChatContext
    newMessage: str
    
class ChatResponse(BaseModel):
    response: str

class SuggestCategoryRequest(BaseModel):
    description: str
    accounts: List[Account]
    fullRawText: Optional[str] = None
    amount: Optional[float] = None
    receiptFileName: Optional[str] = None

class SuggestCategoryResponse(BaseModel):
    accountId: Optional[str] = None
    memberName: Optional[str] = None

# --- PARSING MODELS ---

class LayoutConfig(BaseModel):
    header_center: Dict[str, float] = Field(default_factory=lambda: {"DATE": 40, "OPERATIONS": 80, "DEBIT": 450, "CREDIT": 520, "VALEUR": 580, "SOLDE": 650})
    y_start: int = 0
    y_end: int = 1000
    starting_balance: float = 0.0
    bank_name: str = "UNKNOWN"
    confidence: float = 0.0
    thinking: str = ""

# --- ROBUST PIPELINE MODELS ---
class FinancialScout(BaseModel):
    initial_balance: float = Field(description="Solde initial au début du relevé")
    final_balance: float = Field(description="Solde final à la fin du relevé")

class ColumnConfig(BaseModel):
    width: float = Field(default=80.0, description="Largeur de la colonne")
    offset: float = Field(default=0.0, description="Décalage horizontal par rapport à l'ancre (X_start)")
    reasoning: str = Field(default="", description="Explication du choix de ce réglage")

class ColumnWidths(BaseModel):
    date: ColumnConfig = Field(default_factory=lambda: ColumnConfig(width=40, offset=0, reasoning="Default"))
    description: ColumnConfig = Field(default_factory=lambda: ColumnConfig(width=250, offset=0, reasoning="Default"))
    debit: ColumnConfig = Field(default_factory=lambda: ColumnConfig(width=80, offset=0, reasoning="Default"))
    credit: ColumnConfig = Field(default_factory=lambda: ColumnConfig(width=80, offset=0, reasoning="Default"))
    solde: ColumnConfig = Field(default_factory=lambda: ColumnConfig(width=80, offset=0, reasoning="Default"))
    global_reasoning: str = Field(default="", description="Raisonnement global sur l'ajustement")

class PipelineResult(BaseModel):
    transactions: List[Transaction] = []
    is_mathematically_correct: bool = False
    verification_log: str = ""
    error_page: Optional[int] = None
    retry_count: int = 0
    layout: Optional[Dict] = None

# --- LLM HELPERS ---
def create_llm(model_name: str, temperature: float = 0):
    """
    Creates an LLM instance using Vertex AI (default if configured and GCP project present) or Google AI Studio (fallback).
    Vertex AI uses Google Cloud ADC / Service Account and respects VERTEX_LOCATION (e.g. 'global').
    """
    project_id = os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("PROJECT_ID")
    location = os.getenv("VERTEX_LOCATION", "global")
    use_vertex_env = os.getenv("USE_VERTEX_AI")
    
    # Only use Vertex AI if explicitly requested AND a project is configured
    use_vertex = (use_vertex_env.lower() in ("true", "1", "yes")) if use_vertex_env is not None else bool(project_id)

    callbacks = build_langsmith_callbacks()
    cb_kwargs = {"callbacks": callbacks} if callbacks else {}

    if use_vertex and project_id:
        return ChatGoogleGenerativeAI(
            model=model_name,
            temperature=temperature,
            vertexai=True,
            project=project_id,
            location=location,
            **cb_kwargs,
        )

    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        print("⚠️ Warning: Neither Vertex AI credentials nor GOOGLE_API_KEY could be resolved cleanly.")
    return ChatGoogleGenerativeAI(
        model=model_name,
        temperature=temperature,
        google_api_key=api_key,
        **cb_kwargs,
    )

def get_llm():
    model_name = os.getenv("GEMINI_FLASH_MODEL", "gemini-2.5-flash")
    return create_llm(model_name=model_name, temperature=0)

def get_pro_llm():
    model_name = os.getenv("GEMINI_PRO_MODEL", "gemini-3.1-pro-preview")
    if model_name == "gemini-3-pro-preview":
        model_name = "gemini-3.1-pro-preview"
    return create_llm(model_name=model_name, temperature=0)

def extract_llm_text(response: Any) -> str:
    """Safely extracts string text from LangChain AIMessage even when content is a list of thinking/text blocks."""
    content = getattr(response, "content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        text_parts = []
        for item in content:
            if isinstance(item, str):
                text_parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" and "text" in item:
                    text_parts.append(str(item["text"]))
                elif "text" in item and item.get("type") != "thinking":
                    text_parts.append(str(item["text"]))
        return "\n".join(text_parts).strip()
    return str(content or "").strip()

# --- UTILITY FUNCTIONS ---

def get_user_history_context(user_id: str, limit: int = 200) -> str:
    """
    Retrieves the last VALIDATED transactions from the user to serve as examples.
    This is where the AI 'memory' lives.
    Fail-safe: returns empty string if DB is not connected.
    """
    if not db:
        return "Pas d'historique disponible (Mode Offline/Sans BDD)."

    try:
        # Search for transactions with an assigned accountId (validated by human or confident AI)
        docs = (
            db.collection("users").document(user_id).collection("transactions")
            .where(filter=FieldFilter("accountId", "!=", None))
            .order_by("accountId") # Required by Firestore for != clauses
            .order_by("date", direction=firestore.Query.DESCENDING)
            .limit(limit)
            .stream()
        )
        
        history_lines = []
        for doc in docs:
            data = doc.to_dict()
            # Format a compact example line
            # Ex: "Libellé: Virement Bolomet | Montant: 100.0 | CompteID: 12345"
            line = f"Libellé: '{data.get('description', '')}' | Montant: {data.get('amount')} -> CompteID: {data.get('accountId')}"
            history_lines.append(line)
            
        if not history_lines:
            return "Aucun historique disponible."
            
        return "\n".join(history_lines)
    except Exception as e:
        print(f"Error reading history: {e}")
        return "Erreur lors de la récupération de l'historique."

# --- LANGGRAPH LOGIC ---

class BalanceResult(BaseModel):
    initial_balance: float
    final_balance: float
    thinking: str

class AgentState(BaseModel):
    user_id: str
    pdf_base64: str
    existing_accounts: List[Account] = []
    global_context: str = ""
    
    # Expected balances
    expected_initial_balance: float = 0.0
    expected_final_balance: float = 0.0
    
    # Internal State
    retry_count: int = 0
    recovery_attempts: int = 0
    success_parsing: bool = False
    
    # Results
    extracted_transactions: List[Transaction] = []
    raw_text: str = ""
    page_count: int = 0
    
    # Metadata
    logs: Annotated[List[str], operator.add] = []
    integrity_report: Optional[str] = None
    classification_thinking: str = ""

def balance_scout_node(state: AgentState):
    """Initial node to find starting and ending balances matching test_pipeline.py logic"""
    print("--- [Agent: BALANCE_SCOUT][START] ---")
    import fitz
    import base64
    
    try:
        pdf_bytes = base64.b64decode(state.pdf_base64)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        
        # Get text from first and last page (as in test_pipeline.py)
        text_scout = doc[0].get_text() + "\n" + doc[-1].get_text()
        
        # We also keep the images for better accuracy in Vision (as in test_balance_scout.py)
        p1 = doc[0]
        pix1 = p1.get_pixmap(matrix=fitz.Matrix(2, 2))
        img1_b64 = base64.b64encode(pix1.tobytes("png")).decode('utf-8')
        
        pLast = doc[-1]
        pixLast = pLast.get_pixmap(matrix=fitz.Matrix(2, 2))
        imgLast_b64 = base64.b64encode(pixLast.tobytes("png")).decode('utf-8')
        doc.close()
        
        prompt = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

        Tu es un expert en relevés bancaires suisses (BCV, Raiffeisen, PostFinance).
        Analyse l'image et le texte OCR pour trouver les soldes exacts.
        
        DONNÉES OCR (Utilise-les pour confirmer les chiffres lus sur l'image) :
        {wrap_untrusted_data("bank_statement_ocr", text_scout, max_chars=25000)}
        
        OBJECTIF :
        1. SOLDE INITIAL : Le montant EXACT avant toute transaction. 
        2. SOLDE FINAL : Le montant EXACT après la dernière transaction.
        
        Réponds en JSON uniquement selon BalanceResult.
        """
        
        flash_llm = get_llm()
        # Ensure we use the right schema (BalanceResult is already defined in main.py)
        structured_llm = flash_llm.with_structured_output(BalanceResult)
        
        message = HumanMessage(content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img1_b64}"}},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{imgLast_b64}"}}
        ])
        
        res = structured_llm.invoke([message])
        return {
            "expected_initial_balance": res.initial_balance,
            "expected_final_balance": res.final_balance,
            "logs": [f"BalanceScout : In={res.initial_balance}, Out={res.final_balance}"]
        }
    except Exception as e:
        print(f"Error in BalanceScout: {e}")
        return {"logs": [f"Erreur BalanceScout: {str(e)}"]}

def vision_node(state: AgentState):
    """Vision Extraction: Image/PDF -> Initial check for text content"""
    print("--- [Agent: VISION][INPUT_START] ---")
    
    try:
        pdf_bytes = base64.b64decode(state.pdf_base64)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        page_counts = len(doc)
        
        # Test de présence de texte
        full_text_sample = ""
        for i in range(min(3, page_counts)):
            full_text_sample += doc[i].get_text()
        
        doc.close()
        
        if len(full_text_sample.strip()) > 200:
            return {
                "page_count": page_counts,
                "logs": [f"Document identifié comme PDF natif ({page_counts} pages)."]
            }
        else:
            print("PDF semble être un scan, fallback vers l'IA Vision...")
    except Exception as e:
        print(f"PyMuPDF Error: {e}")

    # Fallback Vision (OCR par IA)
    prompt = f"{PROMPT_INJECTION_SYSTEM_GUARD}\nCopie absolument TOUT le texte visible du document bancaire. Ne saute aucune ligne."
    message = HumanMessage(content=[{"type": "text", "text": prompt}, {"type": "image_url", "image_url": {"url": f"data:application/pdf;base64,{state.pdf_base64}"}}])
    
    try:
        flash_llm = get_llm()
        result = flash_llm.invoke([message])
        return {
            "raw_text": result.content,
            "logs": ["Extraction visuelle (OCR) terminée."]
        }
    except Exception as e:
        return {"logs": [f"Erreur Vision: {str(e)}"]}

def scout_standard_node(state: AgentState):
    """Pipeline A Scout: Programmatic Calibration"""
    print("--- [Agent: SCOUT_STANDARD][START] ---")
    import re
    import fitz
    
    try:
        pdf_bytes = base64.b64decode(state.pdf_base64)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        
        header_center = {"DATE": 40, "OPERATIONS": 80, "DEBIT": 450, "CREDIT": 520, "VALEUR": 580, "SOLDE": 650}
        starting_bal = 0.0
        
        # Calibration sur page 1
        words = doc[0].get_text("words")
        for w in words:
            x0, y0, x1, y1, text = w[0], w[1], w[2], w[3], w[4].upper()
            if y0 < 100 and text in header_center:
                if text == "SOLDE" and x0 < 200: continue
                header_center[text] = (x0 + x1) / 2
            
            if text == "REPORTE":
                line_ws = [sw for sw in words if abs(sw[3]-y1) < 5]
                sol_ws = [sw for sw in line_ws if (sw[0]+sw[2])/2 > 500]
                if sol_ws:
                    val_str = "".join([sw[4] for sw in sol_ws if any(c.isdigit() for c in sw[4])])
                    try: starting_bal = float(val_str.replace(" ", "").replace(",", "."))
                    except: pass

        layout = LayoutConfig(
            header_center=header_center,
            starting_balance=state.expected_initial_balance,
            bank_name="BCV",
            confidence=0.9,
            thinking="Detection programmique basee sur les mots-cles d'en-tete."
        )
        doc.close()
        return {"pipeline_a": PipelineResult(layout=layout), "logs": ["Scout Standard : Calibration terminee."]}
    except Exception as e:
        return {"logs": [f"Erreur Scout Standard: {str(e)}"]}

async def classification_consensus_node(state: AgentState):
    """
    Batch Consensus Classifier: Agent A + Agent B per batch of 10 (in parallel),
    then Judge per batch. All batches run concurrently (semaphore=5).
    """
    print("--- [Agent: CONSENSUS_CLASSIFIER][START] ---")
    all_txns = state.extracted_transactions
    if not all_txns:
        return {"logs": ["Classification : Aucune transaction."]}

    # Log simplified descriptions before classification
    simplified_count = sum(1 for t in all_txns if t.simplifiedDescription)
    print(f"[CLASSIFIER] Input: {len(all_txns)} txns, {simplified_count} with simplifiedDescription")

    # Build shared context once
    accounts_info = "\n".join([
        f"ID: {a.id} | Nom: {a.label} | Type: {a.type} | Description: {a.description or 'N/A'} | Suivi: {'OUI' if a.isMembership else 'NON'} | Contexte IA: {a.iaContext or 'N/A'}" 
        for a in state.existing_accounts
    ])
    history_context = get_user_history_context(state.user_id)
    global_ctx = state.global_context or ""
    
    batch_size = 10
    batches = [all_txns[i : i + batch_size] for i in range(0, len(all_txns), batch_size)]
    print(f"[CLASSIFIER] {len(batches)} batches of {batch_size}")
    
    pro_llm = get_pro_llm()
    struct_list = pro_llm.with_structured_output(ClassifiedTransactionList)
    
    semaphore = asyncio.Semaphore(5)

    async def process_consensus_batch(batch, batch_idx):
        async with semaphore:
            batch_data = []
            for t in batch:
                batch_data.append({
                    "id": t.id,
                    "date": t.date,
                    "amount": t.amount,
                    "description_complete": t.description,
                    "description_simplifiee": t.simplifiedDescription
                })

            polarity_rules = """RÈGLES STRICTES DE POLARITÉ / SIGNE :
1. Montant positif (> 0) : choisir UNIQUEMENT un compte de Type PRODUIT ou MIXTE.
2. Montant négatif (< 0) : choisir UNIQUEMENT un compte de Type CHARGE ou MIXTE.
3. Renseigne TOUJOURS le champ 'accountId' avec l'identifiant exact ('ID') du compte dans le PLAN COMPTABLE (ex: 'acc_123'). Ne mets JAMAIS le nom ou le code du compte."""

            # Agent A (History) & Agent B (Members) in parallel
            wrapped_global = wrap_untrusted_data("global_context", global_ctx, max_chars=8000) if global_ctx else ""
            wrapped_history = wrap_untrusted_data("history_context", history_context, max_chars=12000)
            wrapped_accounts = wrap_untrusted_data("accounts_plan", accounts_info, max_chars=25000)
            wrapped_txns = wrap_untrusted_data("transactions_batch", json.dumps(batch_data, ensure_ascii=False))

            prompt_a = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

Tu es le Comptable A (Expert Historique). Classe chaque transaction dans le bon compte.
Utilise 'description_complete' et 'description_simplifiee' pour vérifier tes choix.
{polarity_rules}
{f"CONTEXTE GLOBAL : {wrapped_global}" if wrapped_global else ""}
HISTORIQUE: {wrapped_history}
PLAN COMPTABLE:
{wrapped_accounts}
TRANSACTIONS: {wrapped_txns}"""

            prompt_b = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

Tu es le Comptable B (Expert Membres). Classe chaque transaction dans le bon compte.
Utilise 'description_simplifiee' pour identifier les noms de personnes.
{polarity_rules}
{f"CONTEXTE GLOBAL : {wrapped_global}" if wrapped_global else ""}
PLAN COMPTABLE:
{wrapped_accounts}
RÈGLES: Si tu détectes un nom de personne, extrais-le dans detectedMemberName et assigne au compte Suivi: OUI.
Utilise le 'Contexte IA' de chaque compte pour affiner ton choix.
TRANSACTIONS: {wrapped_txns}"""
            
            try:
                task_a = struct_list.ainvoke(prompt_a)
                task_b = struct_list.ainvoke(prompt_b)
                res_a, res_b = await asyncio.gather(task_a, task_b)
                
                # Judge (Consensus)
                wrapped_prop_a = wrap_untrusted_data("proposal_a", json.dumps([t.model_dump() for t in res_a.transactions], ensure_ascii=False))
                wrapped_prop_b = wrap_untrusted_data("proposal_b", json.dumps([t.model_dump() for t in res_b.transactions], ensure_ascii=False))
                prompt_j = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

Tu es le Juge. Consolide les résultats des Comptables A et B.
PLAN COMPTABLE:
{wrapped_accounts}
{polarity_rules}
PROPOSITION A: {wrapped_prop_a}
PROPOSITION B: {wrapped_prop_b}
RÈGLE: Priorité à B si un membre est détecté sur un compte Suivi: OUI. Priorité à A sinon. Conserve impérativement le champ 'accountId' exact pour chaque transaction."""

                res_j = await struct_list.ainvoke(prompt_j)
                results = res_j.transactions
                
                # CRITICAL: Preserve simplifiedDescription from original transactions
                batch_map = {t.id: t for t in batch}
                for r in results:
                    orig = batch_map.get(r.id)
                    if orig:
                        r.simplifiedDescription = orig.simplifiedDescription
                        r.fullRawText = orig.fullRawText
                        r.description = orig.description
                
                print(f"  [BATCH {batch_idx}] OK: {len(results)} classified")
                return results
            except Exception as e:
                print(f"  [BATCH {batch_idx}] WARNING: Pro LLM failed ({e}), attempting fallback with Flash LLM...")
                try:
                    flash_llm = get_llm()
                    flash_struct = flash_llm.with_structured_output(ClassifiedTransactionList)
                    task_a = flash_struct.ainvoke(prompt_a)
                    task_b = flash_struct.ainvoke(prompt_b)
                    res_a, res_b = await asyncio.gather(task_a, task_b)
                    
                    prompt_j_fallback = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

Tu es le Juge. Consolide les résultats des Comptables A et B.
PLAN COMPTABLE:
{wrapped_accounts}
{polarity_rules}
PROPOSITION A: {wrap_untrusted_data("proposal_a", json.dumps([t.model_dump() for t in res_a.transactions], ensure_ascii=False))}
PROPOSITION B: {wrap_untrusted_data("proposal_b", json.dumps([t.model_dump() for t in res_b.transactions], ensure_ascii=False))}
RÈGLE: Priorité à B si un membre est détecté sur un compte Suivi: OUI. Priorité à A sinon. Conserve impérativement le champ 'accountId' exact."""

                    res_j = await flash_struct.ainvoke(prompt_j_fallback)
                    results = res_j.transactions
                    batch_map = {t.id: t for t in batch}
                    for r in results:
                        orig = batch_map.get(r.id)
                        if orig:
                            r.simplifiedDescription = orig.simplifiedDescription
                            r.fullRawText = orig.fullRawText
                            r.description = orig.description
                    print(f"  [BATCH {batch_idx}] Fallback Flash OK: {len(results)} classified")
                    return results
                except Exception as e2:
                    print(f"  [BATCH {batch_idx}] ERROR consensus fallback: {e2}")
                    return [ClassifiedTransaction(**t.model_dump(), accountChoiceReasoning=f"Erreur consensus: {str(e)} / {str(e2)}") for t in batch]

    tasks = [process_consensus_batch(b, i) for i, b in enumerate(batches)]
    batch_results = await asyncio.gather(*tasks)
    
    final_txns = [t for batch in batch_results for t in batch]
    
    # Final cleanup
    acc_map = {a.id: a for a in state.existing_accounts}
    for t in final_txns:
        if t.date and "-" in t.date:
            try:
                dt = datetime.strptime(t.date, "%Y-%m-%d")
                t.date = dt.strftime("%d.%m.%y")
            except: pass
            
        # Clear member name if account is NOT a membership tracking account
        acc = acc_map.get(t.accountId)
        if acc and not acc.isMembership:
            t.detectedMemberName = None

    final_txns.sort(key=lambda x: str(x.date or "1900-01-01"))

    # Log output to confirm simplifiedDescription survived
    final_simplified = sum(1 for t in final_txns if t.simplifiedDescription)
    print(f"[CLASSIFIER] Output: {len(final_txns)} txns, {final_simplified} with simplifiedDescription")
    
    return {
        "extracted_transactions": final_txns,
        "logs": [f"Classification Consensus : {len(final_txns)} transactions (A+B+Judge par batch de {batch_size})."]
    }


async def description_simplifier_node(state: AgentState):
    """
    New Agent: Simplifies transaction descriptions by removing noise (accounts, addresses, etc.)
    while keeping names and communication info.
    """
    print("--- [Agent: SIMPLIFIER][START] ---")
    all_txns = state.extracted_transactions
    if not all_txns: return {"logs": ["Simplification : Aucune transaction."]}

    batch_size = 20
    batches = [all_txns[i : i + batch_size] for i in range(0, len(all_txns), batch_size)]
    
    flash_llm = get_llm()
    
    class SimplifiedTxn(BaseModel):
        id: str
        simplifiedDescription: str

    class SimplifiedList(BaseModel):
        results: List[SimplifiedTxn]

    struct_llm = flash_llm.with_structured_output(SimplifiedList)
    semaphore = asyncio.Semaphore(5)

    async def process_batch(batch, idx):
        async with semaphore:
            prompt = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

Tu es un expert en simplification de relevés bancaires suisses.

MISSION : Pour chaque transaction, simplifie la description pour ne garder que l'essentiel.

RÈGLES DE SIMPLIFICATION :
1. **VIRT** : Garde impérativement le mot "VIRT" au début si la transaction est un virement (présence de VIRT dans le texte original).
2. **NOM** : Le nom de la personne ou entreprise (ex: "Cedric Widmer", "Coop", "La Tribu du Grand Lac").
3. **COMMUNICATION** : Le message après "COMMUNICATIONS:" ou "MOTIF:" (ex: "cotisation 2025").

FORMAT DE SORTIE : "[VIRT] Nom - Communication" (Le bloc [VIRT] est optionnel, n'inclus que si présent).

SUPPRIMER :
- Numéros de compte, IBAN, références (REF, NOTRE REF, BVR)
- Adresses postales (rues, codes postaux, villes)
- Codes techniques SAUF VIRT (CPTE, BANC, TVA, CHE-)
- Dates techniques et montants
- Mots-clés (DONNEUR D'ORDRE, BÉNÉFICIAIRE, etc.)

EXEMPLES :
- "31.03.26 VIRT BANC Cedric Widmer et Evely NOTRE REF.: 692... DONNEUR D'ORDRE: CHE-116... Cedric Widmer et Evelyne Faivre Wid Bleu Avenue..." → "VIRT Cedric Widmer et Evelyne Faivre"
- "VIRT CPTE DROUET E. & JENNY C. NOTRE REF.: 260... DONNEUR D'ORDRE: DROUET EMMANUEL ET JENNY... COMMUNICATIONS: Robin Jenny, cotisation TDGL..." → "VIRT Drouet Emmanuel et Jenny - Robin Jenny, cotisation TDGL"
- "PAIEMENT COOP PRONTO 1234 MORGES" → "Coop Pronto Morges"

TRANSACTIONS : {wrap_untrusted_data("simplifier_transactions", json.dumps([{'id': t.id, 'description': t.description} for t in batch], ensure_ascii=False))}"""

            try:
                res = await struct_llm.ainvoke(prompt)
                return res.results
            except Exception as e:
                print(f"Error Simplifier Batch {idx}: {e}")
                return [SimplifiedTxn(id=t.id, simplifiedDescription=t.description) for t in batch]

    tasks = [process_batch(b, i) for i, b in enumerate(batches)]
    results = await asyncio.gather(*tasks)
    flat_results = {r.id: r.simplifiedDescription for batch in results for r in batch}

    print(f"[SIMPLIFIER] Got {len(flat_results)} simplified descriptions from LLM")
    
    for t in all_txns:
        simplified = flat_results.get(t.id, t.description)
        t.simplifiedDescription = simplified
        t.description = simplified

    print(f"[SIMPLIFIER] Sample count checked: {min(3, len(all_txns))} txns")

    return {
        "extracted_transactions": all_txns,
        "logs": [f"Simplification : {len(all_txns)} descriptions traitées ({len(flat_results)} simplifiées par IA)."]
    }


# --- NEW ROBUST PIPELINE NODE ---

def group_horizontal_words(words, boundaries=[]):
    if not words:
        return []
    lines = {}
    for w in words:
        y_mid = (w[1] + w[3]) / 2.0
        matched_y = None
        for ly in lines:
            if abs(ly - y_mid) < 3.0:
                matched_y = ly
                break
        if matched_y is None:
            lines[y_mid] = [w]
        else:
            lines[matched_y].append(w)
            
    grouped_words = []
    for ly in sorted(lines.keys()):
        line_words = sorted(lines[ly], key=lambda w: w[0])
        i = 0
        while i < len(line_words):
            curr = list(line_words[i])
            while i + 1 < len(line_words):
                nxt = line_words[i+1]
                gap = nxt[0] - curr[2]
                is_curr_num = any(c.isdigit() for c in curr[4])
                is_nxt_num = any(c.isdigit() for c in nxt[4])
                is_separator = nxt[4] in ["'", "’", "`", ",", "."] or curr[4] in ["'", "’", "`", ",", "."]
                
                # Check if we cross any column boundary
                crosses_boundary = False
                for b in boundaries:
                    if curr[2] < b < nxt[0]:
                        crosses_boundary = True
                        break
                
                if gap < 12.0 and not crosses_boundary and (is_curr_num or is_nxt_num) and (
                    (is_curr_num and is_nxt_num) or is_separator or 
                    re.match(r"^[\d'’,.]+$", curr[4]) or re.match(r"^[\d'’,.]+$", nxt[4])
                ):
                    connector = " "
                    curr[2] = nxt[2]
                    curr[4] = curr[4] + connector + nxt[4]
                    i += 1
                else:
                    break
            grouped_words.append(curr)
            i += 1
            
    grouped_words.sort(key=lambda w: (w[1], w[0]))
    return grouped_words

def robust_parsing_node(state: AgentState):
    """
    Robust Parsing Node: Extrait les transactions en utilisant la méthode d'ancrage X/Y
    et d'audit mathématique développée dans test_pipeline.py.
    """
    print("--- [Agent: ROBUST_PARSING][START] ---")
    import re
    import fitz
    import unicodedata
    import json

    def normalize(s):
        return "".join(c for c in unicodedata.normalize('NFD', s) if unicodedata.category(c) != 'Mn').upper()

    def parse_amount(val):
        if not val: return 0.0
        text = " ".join(val) if isinstance(val, list) else str(val)
        # On ne supprime l'espace/apostrophe QUE s'il est entre deux chiffres (ex: 1 500 -> 1500)
        clean_val = re.sub(r"(\d)[ '’ ](\d)", r"\1\2", text)
        clean_val = clean_val.replace(",", ".")
        numbers = re.findall(r"-?\d+\.\d+|-?\d+", clean_val)
        if not numbers: return 0.0
        for n in reversed(numbers):
            if "." in n:
                return round(float(n), 2)
        return round(float(numbers[-1]), 2)

    try:
        pdf_bytes = base64.b64decode(state.pdf_base64)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        
        # 1. Ancrage IA (Header discovery) - Copied from test_pipeline.py
        words_p0 = [{"text": w[4], "x_min": w[0], "x_max": w[2], "y_mid": (w[1]+w[3])/2, "x_mid": (w[0]+w[2])/2} for w in doc[0].get_text("words")]
        headers = [w for w in words_p0 if w["y_mid"] < 600]
        
        class HeaderLabels(BaseModel):
            date: str = Field(description="Mot exact pour la colonne Date (VALEUR de préférence)")
            description: str = Field(description="Mot exact pour la colonne Description (OPERATIONS de préférence)")
            debit: str = Field(description="Mot exact pour Débit")
            credit: str = Field(description="Mot exact pour Crédit")
            solde: str = Field(description="Mot exact pour Solde")
            reasoning: str = Field(description="Pourquoi ces choix ?")

        prompt_header = f"""
        Tu es un expert en analyse de relevés bancaires.
        Voici les mots du haut de page : {[{"t": w['text'], "x": round(w['x_min']), "y": round(w['y_mid'])} for w in headers]}
        
        MISSION :
        1. Identifie la langue (FR, DE, EN).
        2. Trouve la ligne d'en-tête (Date, Texte, Débit, Crédit, Solde).
        3. Choisis le mot EXACT tel qu'écrit dans la liste :
           - Date : Choisis IMPÉRATIVEMENT 'VALEUR' ou 'VALUTA' si présents (priorité sur 'DATE').
           - Description : Préfère 'OPERATIONS' ou 'TEXTE' à 'DETAIL'.
        
        Réponds en JSON HeaderLabels.
        """
        flash_llm = get_llm()
        labels = flash_llm.with_structured_output(HeaderLabels).invoke([HumanMessage(content=prompt_header)])
        print("    [ANCRAGE IA] Labels anchored")

        anchors = {}
        target_y = -1
        # Priority to VALEUR/VALUTA
        for w in headers:
            txt = normalize(w["text"])
            if txt in ["VALEUR", "VALUTA", "VAL"]:
                target_y = w["y_mid"]
                break
        
        if target_y == -1:
            for w in headers:
                if normalize(w["text"]) == "DATE":
                    target_y = w["y_mid"]
                    break
        
        if target_y == -1: target_y = headers[0]["y_mid"] # Fallback

        for w in headers:
            if abs(w["y_mid"] - target_y) > 15: continue
            
            def is_match(word_text, target_label):
                w_norm = normalize(word_text)
                t_norm = normalize(target_label)
                if len(w_norm) < 3: return False
                return w_norm in t_norm or t_norm in w_norm

            if is_match(w["text"], labels.date) and "date" not in anchors: anchors["date"] = w
            if is_match(w["text"], labels.description) and "description" not in anchors: anchors["description"] = w
            if is_match(w["text"], labels.debit) and "debit" not in anchors: anchors["debit"] = w
            if is_match(w["text"], labels.credit) and "credit" not in anchors: anchors["credit"] = w
            if is_match(w["text"], labels.solde) and "solde" not in anchors: anchors["solde"] = w

        # 2. Scout des lignes (Y-Anchors) - get_y_anchors logic
        date_anchor = anchors.get("date", {"x_min": 40, "x_max": 80})
        x_start = date_anchor.get("x_min", 20)
        x_range = (x_start - 10, x_start + 45)
        
        y_anchors = {}
        date_pattern = re.compile(r"^\d{1,2}\.\d{1,2}(\.\d{2,4})?$")
        
        for i in range(len(doc)):
            page_words = doc[i].get_text("words")
            y_list = []
            limit_y = target_y + 10 if i == 0 else 50
            
            footer_y = doc[i].rect.height
            for w in page_words:
                txt = w[4].upper()
                if any(k in txt for k in ["TOTAL", "SOLDE", "PAGE", "REPORT"]) and w[1] > doc[i].rect.height * 0.75:
                    footer_y = w[1]
                    break

            for w in page_words:
                center_x = (w[0] + w[2]) / 2
                if limit_y < w[1] < footer_y and x_range[0] <= center_x <= x_range[1]:
                    if date_pattern.match(w[4]) and not any(c.isalpha() for c in w[4]):
                        y_list.append(round(w[1], 2))
            
            unique_ys = []
            if y_list:
                y_list.sort()
                unique_ys.append(y_list[0])
                for y in y_list[1:]:
                    if y - unique_ys[-1] > 5: unique_ys.append(y)
            y_anchors[i] = unique_ys

        # 3. Extraction - extract_raw_transactions logic
        widths = ColumnWidths()
        
        column_centers = []
        for role in ["date", "description", "debit", "credit", "solde"]:
            anchor_info = anchors.get(role)
            anchor_x = anchor_info["x_mid"] if (anchor_info and "x_mid" in anchor_info) else 0
            if anchor_x == 0:
                anchor_x = {"date": 40, "description": 200, "debit": 440, "credit": 510, "solde": 650}.get(role, 0)
            cfg = getattr(widths, role, None)
            offset = cfg.offset if cfg else 0.0
            column_centers.append(anchor_x + offset)
            
        column_centers.sort()
        boundaries = [(column_centers[i] + column_centers[i+1]) / 2.0 for i in range(len(column_centers)-1)]
        
        all_raw_txns = []
        
        # Determine header_y from the first page (ancre Date)
        first_page_ys = y_anchors.get(0, [])
        header_y = first_page_ys[0] if first_page_ys else 150
        
        # Sort pages to process sequentially
        sorted_pages = sorted(y_anchors.keys())

        for p_idx in sorted_pages:
            ys = y_anchors[p_idx]
            page = doc[p_idx]
            page_limit = page.rect.height
            page_words = page.get_text("words")
            valid_ys = sorted(ys)
            
            # --- 1. DYNAMIC HEADER DETECTION ---
            current_header_y = header_y
            for w in page_words:
                if any(k in w[4].upper() for k in ["DATE", "OPERATIONS", "DETAIL", "VALEUR"]) and w[1] < 500:
                    current_header_y = w[3]
                    break

            # --- 2. FOOTER DETECTION ---
            footer_y = page_limit
            # Safety: ignore dates too high (header noise)
            valid_ys = [y for y in valid_ys if y > current_header_y + 5]

            for w in page_words:
                txt = w[4].upper()
                last_y = valid_ys[-1] if valid_ys else current_header_y
                # Un mot-clé n'est un pied de page QUE s'il est sous la dernière transaction 
                # ET dans la moitié inférieure de la page (pour ne pas confondre avec le REPORT du haut)
                if any(k in txt for k in ["TOTAL", "SOLDE", "PAGE", "REPORT", "AVIS", "VAUDOISE", "EXTOURNE", "AVISER"]) \
                   and w[1] > last_y and w[1] > page_limit * 0.5:
                    footer_y = min(footer_y, w[1] - 2)

            # --- 3. ORPHAN DETECTION ---
            current_ranges = []
            if p_idx > 0:
                first_date_y = valid_ys[0] if valid_ys else footer_y
                if first_date_y > current_header_y + 10:
                    current_ranges.append({"y_start": current_header_y + 2, "y_end": first_date_y - 2, "is_orphan": True})
            
            # --- 4. TRANSACTION RANGES ---
            for i, y in enumerate(valid_ys):
                y_end = valid_ys[i+1]-1 if i < len(valid_ys)-1 else footer_y
                if y_end - y > 5:
                    current_ranges.append({"y_start": y-2, "y_end": y_end, "is_orphan": False})

            for r in current_ranges:
                rect = fitz.Rect(0, r['y_start'], page.rect.width, r['y_end'])
                words_in_tx = page.get_text("words", clip=rect)
                words_in_tx = group_horizontal_words(words_in_tx, boundaries)
                words_in_tx.sort(key=lambda w: (w[1], w[0]))
                
                tx_data = {
                    "date": [], "desc": [], "debit": [], "credit": [], "solde": [],
                    "is_orphan": r["is_orphan"],
                    "page_idx": p_idx,
                    "y_start": r["y_start"],
                    "y_end": r["y_end"],
                    "words_in_tx": words_in_tx
                }
                
                for w in words_in_tx:
                    x0, y0, x1, y1, txt = w[:5]
                    x_mid = (x0 + x1) / 2
                    is_num = any(c.isdigit() for c in txt) and not any(c.isalpha() for c in txt)
                    is_near_top = (y1 - r["y_start"]) < 12
                    
                    def get_col_range(role, cfg):
                        anchor_info = anchors.get(role)
                        anchor_x = anchor_info["x_mid"] if anchor_info else 0
                        if anchor_x == 0: 
                            anchor_x = {"date": 40, "description": 200, "debit": 440, "credit": 510, "solde": 650}.get(role, 0)
                        x_min = anchor_x + cfg.offset - (cfg.width / 2)
                        return x_min, x_min + cfg.width

                    # Restricted X-Range check for all columns
                    date_rng = get_col_range("date", widths.date)
                    debit_rng = get_col_range("debit", widths.debit)
                    credit_rng = get_col_range("credit", widths.credit)
                    solde_rng = get_col_range("solde", widths.solde)
                    desc_rng = get_col_range("description", widths.description)

                    if date_rng[0] <= x_mid <= date_rng[1]: 
                        tx_data["date"].append(txt)
                    elif is_num and is_near_top and debit_rng[0] <= x1 <= debit_rng[1]: 
                        tx_data["debit"].append(txt)
                    elif is_num and is_near_top and credit_rng[0] <= x1 <= credit_rng[1]: 
                        tx_data["credit"].append(txt)
                    elif is_num and is_near_top and solde_rng[0] <= x1 <= solde_rng[1]: 
                        tx_data["solde"].append(txt)
                    elif desc_rng[0] <= x_mid <= desc_rng[1]:
                        tx_data["desc"].append(txt)
                
                tx_data["raw_line"] = " ".join([w[4] for w in words_in_tx])
                all_raw_txns.append(tx_data)

        # 4. Nettoyage et conversion vers Transaction
        final_txns = []
        date_clean_pattern = re.compile(r"\d{1,2}\.\d{1,2}\.\d{2,4}")
        verification_5cts_count = 0
        rectified_5cts_count = 0
        
        for t in all_raw_txns:
            # Handle orphan merging
            if t.get("is_orphan") and final_txns:
                extra_desc = " ".join(t["desc"]).replace("\n", " ").strip()
                # Case-insensitive removal of artifacts
                clean_extra = extra_desc
                for noise in ["SOLDE A REPORTER", "REPORT", "SOLDE EN VOTRE FAVEUR"]:
                    clean_extra = re.sub(re.escape(noise), "", clean_extra, flags=re.IGNORECASE)
                
                if clean_extra.strip():
                    final_txns[-1].description += " " + clean_extra.strip()
                continue

            all_text_for_date = " ".join(t["date"] + t["desc"])
            found_date = date_clean_pattern.search(all_text_for_date)
            date_str = found_date.group(0) if found_date else ""
            
            d_val = parse_amount(t["debit"])
            c_val = parse_amount(t["credit"])
            s_val = parse_amount(t["solde"])
            
            amount = c_val if c_val != 0 else -d_val

            # --- OUTIL DE VÉRIFICATION 2ÈME PASSE AVEC LES VRAIS NOMBRES DU PDF ORIGINAL ---
            # Activé pour toute transaction dont le montant n'est pas un multiple de 5 centimes
            abs_amt = round(abs(amount), 2)
            if amount != 0 and round(abs_amt * 100) % 5 != 0:
                verification_5cts_count += 1
                p_idx = t.get("page_idx", 0)
                page = doc[p_idx]
                y_start = t.get("y_start", 0)
                y_end = t.get("y_end", 0)
                tx_rect = fitz.Rect(0, max(0, y_start - 3), page.rect.width, min(page.rect.height, y_end + 3))
                
                # Extraction directe des mots et textes réels imprimés dans la zone PDF
                raw_words = page.get_text("words", clip=tx_rect)
                raw_text_clip = page.get_text("text", clip=tx_rect)
                
                sources_text = [
                    " ".join(t.get("debit", []) + t.get("credit", [])),
                    " ".join([w[4] for w in raw_words]),
                    raw_text_clip,
                    t.get("raw_line", "")
                ]
                
                # Extraire tous les vrais nombres décimaux à 2 chiffres présents dans le document PDF
                real_numbers_pdf = []
                for src in sources_text:
                    if not src: continue
                    clean_src = re.sub(r"(\d)[ '’ ](\d)", r"\1\2", src).replace(",", ".")
                    for m in re.finditer(r"\b(\d+\.\d{2})\b", clean_src):
                        real_numbers_pdf.append((round(float(m.group(1)), 2), m.group(1)))
                
                sign = 1 if amount > 0 else -1
                corrected = False
                
                # 1. Si un vrai nombre dans le PDF est un multiple de 5 centimes à ±0.01 ou ±0.02 (ex: 170.70 au lieu de 170.69)
                for num_val, raw_str in real_numbers_pdf:
                    if round(num_val * 100) % 5 == 0 and abs(num_val - abs_amt) <= 0.02:
                        corrected_amount = sign * num_val
                        print("  [VÉRIFICATION PDF 5 CTS] Montant rectifié via ancrage PDF.")
                        amount = corrected_amount
                        rectified_5cts_count += 1
                        corrected = True
                        break
                        
                # 2. Si le montant non multiple de 5 centimes est bien présent tel quel dans le PDF, on confirme qu'il est exact
                if not corrected:
                    exact_match = any(num_val == abs_amt for num_val, _ in real_numbers_pdf)
                    if exact_match:
                        print("  [VÉRIFICATION PDF 5 CTS] Montant confirmé via ancrage PDF.")

            description = " ".join(t["desc"]).replace("\n", " ").strip()
            
            # Case-insensitive removal of artifacts from main description
            for noise in ["SOLDE A REPORTER", "REPORT", "SOLDE EN VOTRE FAVEUR"]:
                description = re.sub(re.escape(noise), "", description, flags=re.IGNORECASE)
            description = description.strip()
            
            # Stable unique ID based on content (SHA-256)
            txn_id = hashlib.sha256(f"{date_str}|{description}|{amount}".encode("utf-8")).hexdigest()[:32]
            
            final_txns.append(Transaction(
                id=f"tx_{txn_id}",
                date=date_str,
                description=description,
                amount=amount,
                runningBalance=s_val if s_val != 0 else None,
                fullRawText=t.get("raw_line", "")
            ))
        
        doc.close()
        
        # 5. Math validation (Verification logic from test_pipeline.py)
        expected_delta = round(state.expected_final_balance - state.expected_initial_balance, 2)
        total_c = sum(t.amount for t in final_txns if t.amount > 0)
        total_d = sum(abs(t.amount) for t in final_txns if t.amount < 0)
        calc_delta = round(total_c - total_d, 2)
        
        is_ok = abs(calc_delta - expected_delta) < 0.05
        
        parsing_logs = [
            f"Robust Parsing : {len(final_txns)} transactions extraites.",
            f"Audit mathématique : {'OK' if is_ok else 'ÉCHEC'} (Delta calculé: {calc_delta} vs Attendu: {expected_delta})"
        ]
        if verification_5cts_count > 0:
            parsing_logs.append(f"Vérification 5 centimes : {verification_5cts_count} transaction(s) non-multiples contrôlée(s) sur le PDF original ({rectified_5cts_count} rectifiée(s)).")
        
        return {
            "extracted_transactions": final_txns,
            "success_parsing": True,
            "logs": parsing_logs
        }

    except Exception as e:
        import traceback
        traceback.print_exc()
        return {"logs": [f"Erreur Robust Parsing: {str(e)}"]}

# Build Graph
workflow = StateGraph(AgentState)

workflow.add_node("vision", vision_node)
workflow.add_node("balance_scout", balance_scout_node)
workflow.add_node("robust_parsing", robust_parsing_node)

# Simplification Phase
workflow.add_node("simplifier", description_simplifier_node)

# Classification Phase
workflow.add_node("classifier", classification_consensus_node)

# --- Edges Definition ---
workflow.set_entry_point("vision")
workflow.add_edge("vision", "balance_scout")
workflow.add_edge("balance_scout", "robust_parsing")
workflow.add_edge("robust_parsing", "simplifier")
workflow.add_edge("simplifier", "classifier")
workflow.add_edge("classifier", END)

compiled_app = workflow.compile()

# --- ENDPOINTS ---

import time as _time

try:
    from email_security import (
        EmailRateLimiter,
        build_invoice_payment_email,
        is_safe_firestore_segment,
        resolve_compta_caissier_emails_from_db,
        user_can_send_email,
        validate_and_sanitize_email_payload,
        verified_token_email,
        verify_mailer_secret,
    )
    from request_security import (
        AI_RATE_LIMIT_MAX_REQUESTS,
        AI_RATE_LIMIT_WINDOW_SEC,
        ALLOWED_RECEIPT_MIMES,
        ALLOWED_STATEMENT_MIMES,
        BoundedRoleCache,
        InvalidUploadMediaError,
        MAX_PDF_PAGES,
        MAX_RECEIPT_BYTES,
        MAX_STATEMENT_BYTES,
        PayloadTooLargeError,
        read_upload_bounded,
        validate_base64_receipt_payload,
        validate_pdf_page_count,
        validate_upload_mime,
    )
except ImportError:
    from backend.email_security import (
        EmailRateLimiter,
        build_invoice_payment_email,
        is_safe_firestore_segment,
        resolve_compta_caissier_emails_from_db,
        user_can_send_email,
        validate_and_sanitize_email_payload,
        verified_token_email,
        verify_mailer_secret,
    )
    from backend.request_security import (
        AI_RATE_LIMIT_MAX_REQUESTS,
        AI_RATE_LIMIT_WINDOW_SEC,
        ALLOWED_RECEIPT_MIMES,
        ALLOWED_STATEMENT_MIMES,
        BoundedRoleCache,
        InvalidUploadMediaError,
        MAX_PDF_PAGES,
        MAX_RECEIPT_BYTES,
        MAX_STATEMENT_BYTES,
        PayloadTooLargeError,
        read_upload_bounded,
        validate_base64_receipt_payload,
        validate_pdf_page_count,
        validate_upload_mime,
    )

_DEFAULT_SUPER_ADMIN_EMAILS = frozenset({
    "jean.francois.knebel@gmail.com",
    "jean-francois@knebel.ch",
    "quokka@tdgl.ch",
})


def _load_super_admin_emails(raw_env: Optional[str] = None) -> set[str]:
    """Charge la liste des e-mails super-admin depuis SUPER_ADMIN_EMAILS (ou valeurs par défaut)."""
    val = os.getenv("SUPER_ADMIN_EMAILS") if raw_env is None else raw_env
    if isinstance(val, str) and val.strip():
        return {
            item.strip().lower()
            for item in val.replace(";", ",").split(",")
            if "@" in item.strip()
        }
    return set(_DEFAULT_SUPER_ADMIN_EMAILS)


_SUPER_ADMIN_EMAILS = _load_super_admin_emails()
_EMAIL_RATE_LIMITER = EmailRateLimiter()
_AI_RATE_LIMITER = EmailRateLimiter(
    max_requests=AI_RATE_LIMIT_MAX_REQUESTS,
    window_seconds=AI_RATE_LIMIT_WINDOW_SEC,
)
_VALID_ROLES = {
    "admin",
    "caissier",
    "comptable",
    "verificateur",
    "viewer",
    "uploader",
    "responsable_location",
    "location",
}
_ROLE_CACHE = BoundedRoleCache(positive_ttl_sec=60.0, negative_ttl_sec=15.0, max_entries=1000)

def _is_valid_role(raw_role: Any) -> bool:
    return isinstance(raw_role, str) and raw_role.strip().lower() in _VALID_ROLES

def _user_has_any_role(uid: str, email: str) -> bool:
    norm_email = (email or "").strip().lower()
    if norm_email in _SUPER_ADMIN_EMAILS:
        return True
    if not db:
        return False

    now = _time.monotonic()
    cache_key = (uid, norm_email)
    cached = _ROLE_CACHE.get_valid(cache_key, now)
    if cached is not None:
        return cached

    has_role = False
    lookup_failed = False
    try:
        # 1. Check if user is admin/creator of any organization
        for org_doc in db.collection("organizations").stream():
            org_data = org_doc.to_dict() or {}
            org_admin_email = (org_data.get("adminEmail") or "").strip().lower()
            if (
                org_data.get("createdBy") == uid
                or org_data.get("adminUid") == uid
                or (norm_email and org_admin_email == norm_email)
            ):
                has_role = True
                break

        # 2. Check organization members and direct comptabilité members via collection_group("members")
        if not has_role:
            for m_doc in db.collection_group("members").stream():
                m_data = m_doc.to_dict() or {}
                m_email = (m_data.get("email") or "").strip().lower()
                m_id_lower = m_doc.id.strip().lower()
                matches = (
                    m_doc.id == uid
                    or m_data.get("uid") == uid
                    or (norm_email and (m_email == norm_email or m_id_lower == norm_email))
                )
                if not matches:
                    continue
                if (m_data.get("status") or "approved").strip().lower() != "approved":
                    continue

                if _is_valid_role(m_data.get("role")):
                    has_role = True
                    break

                compta_access = m_data.get("comptaAccess")
                if isinstance(compta_access, dict) and any(_is_valid_role(v) for v in compta_access.values()):
                    has_role = True
                    break
    except Exception as role_err:
        print(f"Role lookup failed for uid={uid}: {role_err}")
        has_role = False
        lookup_failed = True

    if not lookup_failed:
        _ROLE_CACHE.store(cache_key, has_role, now)
    return has_role

async def verify_firebase_token(authorization: Optional[str] = Header(default=None)):
    """Verifies the Firebase ID Token and ensures the user has at least one active role."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header.")
    token = authorization.split("Bearer ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty Bearer token.")
    if not firebase_admin._apps:
        raise HTTPException(status_code=500, detail="Firebase Admin not initialized on server.")
    try:
        decoded = firebase_auth.verify_id_token(token)
    except Exception as auth_err:
        print(f"Firebase token verification failed: {auth_err}")
        raise HTTPException(status_code=401, detail="Invalid or expired Firebase ID token.")

    if decoded.get("superAdmin") is True:
        return decoded

    uid = decoded.get("uid") or ""
    email = verified_token_email(decoded)
    if not _user_has_any_role(uid, email):
        raise HTTPException(
            status_code=403,
            detail="Aucun role attribue. Demandez a un administrateur de vous activer l'acces."
        )
    return decoded

async def verify_and_rate_limit_ai_user(decoded: dict = Depends(verify_firebase_token)) -> dict:
    """Enforces per-authenticated-user rate limiting (15/60s) on AI endpoints."""
    uid = decoded.get("uid") or ""
    email = verified_token_email(decoded)
    actor_key = uid or email or "anon"
    if not _AI_RATE_LIMITER.allow(actor_key):
        raise HTTPException(
            status_code=429,
            detail="Too many AI requests. Please retry in a minute.",
        )
    return decoded

@app.get("/health")
def health_check():
    return {"status": "ok", "service": "AssoCompta Backend"}

@app.post("/process-bank-statement")
async def process_statement(
    file: UploadFile = File(...),
    accounts: str = Form(...),
    userId: Optional[str] = Form(default=None),
    context: Optional[str] = Form(""),
    decoded_token: dict = Depends(verify_and_rate_limit_ai_user),
):
    try:
        effective_user_id = (decoded_token.get("uid") or "").strip()
        if not effective_user_id:
            raise HTTPException(status_code=401, detail="Authenticated token missing uid.")
        print(f"Processing bank statement upload (context_len={len(context) if context else 0})")
        content = await read_upload_bounded(file, MAX_STATEMENT_BYTES)
        validate_upload_mime(file.content_type, ALLOWED_STATEMENT_MIMES, content)
        validate_pdf_page_count(content, MAX_PDF_PAGES, open_pdf_fn=fitz.open)
        b64_pdf = base64.b64encode(content).decode("utf-8")
        
        # Safe Account Parsing
        try:
            raw_accounts = json.loads(accounts)
            accounts_list = [Account(**a) for a in raw_accounts]
            # Log accounts with iaContext for debugging
            accounts_with_context = [a for a in accounts_list if a.iaContext]
            print(f"Accounts received: {len(accounts_list)} total, {len(accounts_with_context)} with iaContext")
        except Exception as e:
            print(f"Account parsing error: {e}")
            raise HTTPException(status_code=400, detail="Invalid accounts JSON format")
        
        initial_state = AgentState(
            user_id=effective_user_id,
            pdf_base64=b64_pdf,
            existing_accounts=accounts_list,
            global_context=context or ""
        )
        
        _t0 = _time.monotonic()
        _graph_cfg = build_runnable_config("process-bank-statement", tags=["langgraph", "statement"])
        output = (
            await compiled_app.ainvoke(initial_state, config=_graph_cfg)
            if _graph_cfg.get("callbacks")
            else await compiled_app.ainvoke(initial_state)
        )
        
        # DEBUG: Log simplifiedDescription presence before returning
        txns_out = output["extracted_transactions"]
        simplified_count = sum(1 for t in txns_out if getattr(t, 'simplifiedDescription', None))
        print(f"[ENDPOINT] Returning {len(txns_out)} transactions, {simplified_count} with simplifiedDescription")
        emit_ai_metric(
            endpoint="/process-bank-statement",
            duration_ms=(_time.monotonic() - _t0) * 1000.0,
            model=os.getenv("GEMINI_PRO_MODEL", "gemini-3.1-pro-preview"),
            extra={"tx_count": len(txns_out), "page_count": int(output.get("page_count") or 0)},
        )
        
        return {
            "transactions": txns_out,
            "detected_dates": output.get("detected_dates", []),
            "parser_output": output.get("raw_text", ""),
            "logs": output["logs"]
        }
        
    except PayloadTooLargeError as size_err:
        raise HTTPException(status_code=413, detail=str(size_err))
    except InvalidUploadMediaError as media_err:
        raise HTTPException(status_code=400, detail=str(media_err))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=build_safe_500_detail(e, "process-bank-statement"))

@app.post("/process-receipt", dependencies=[Depends(verify_and_rate_limit_ai_user)])
async def process_receipt(
    file: UploadFile = File(...),
    transactions: str = Form(...) 
):
    try:
        print(f"Processing receipt ({file.content_type})")
        content = await read_upload_bounded(file, MAX_RECEIPT_BYTES)
        norm_mime = validate_upload_mime(file.content_type, ALLOWED_RECEIPT_MIMES, content)
        
        # If it's a PDF, we convert the first page to an image for Gemini Vision
        if norm_mime == "application/pdf":
            validate_pdf_page_count(content, MAX_PDF_PAGES, open_pdf_fn=fitz.open)
            pdf_doc = None
            try:
                pdf_doc = fitz.open(stream=content, filetype="pdf")
                first_page = pdf_doc.load_page(0)
                pix = first_page.get_pixmap(matrix=fitz.Matrix(2, 2)) # 2x zoom for better text readability
                content = pix.tobytes("jpeg")
                mime_type = "image/jpeg"
            except Exception as e:
                print(f"PDF conversion error: {e}")
                raise HTTPException(status_code=400, detail="Could not read PDF file")
            finally:
                if pdf_doc is not None:
                    pdf_doc.close()
        else:
            mime_type = norm_mime

        b64_file = base64.b64encode(content).decode("utf-8")
        
        try:
            raw_txns = json.loads(transactions)
            txns_list = [Transaction(**t) for t in raw_txns]
        except Exception as e:
            print(f"Transactions parsing error: {e}")
            raise HTTPException(status_code=400, detail="Invalid transactions JSON format")
            
        flash_llm = get_llm()
        structured_llm = flash_llm.with_structured_output(ReceiptExtraction)
        
        prompt = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

        Analyse cette pièce comptable (reçu/facture).
        Extrais à minima et dans cet ordre d'importance :
        1. Le montant TOTAL (amount) en float.
        2. Le contenu/marchand/description (content).
        3. La date (date) au format YYYY-MM-DD.
        4. isRefund (booléen) : true si c'est explicitement un "Avoir" ou "Remboursement" ou "Refund", false sinon.
        """
        
        message = HumanMessage(
            content=[
                {"type": "text", "text": prompt},
                {
                    "type": "image_url", 
                    "image_url": {"url": f"data:{mime_type};base64,{b64_file}"}
                }
            ]
        )
        
        _t0 = _time.monotonic()
        extraction = structured_llm.invoke([message])
        emit_ai_metric(
            endpoint="/process-receipt",
            duration_ms=(_time.monotonic() - _t0) * 1000.0,
            model=os.getenv("GEMINI_FLASH_MODEL", "gemini-2.5-flash"),
            extra={"has_amount": extraction.amount is not None},
        )
        print(f"Receipt extracted (has_amount={extraction.amount is not None}, is_refund={getattr(extraction, 'isRefund', False)})")
        
        matched_id = None
        
        if extraction.amount is not None:
            target_amount = abs(extraction.amount)
            unlinked_txns = [t for t in txns_list if not t.receiptUrl]
            
            # 3. Sécurité sur les Signes : On cherche des débits (-) par défaut, sauf si isRefund
            if getattr(extraction, "isRefund", False):
                print("Reçu de type Remboursement/Avoir détecté. Recherche de Crédit (montant > 0).")
                filtered_txns = [t for t in unlinked_txns if t.amount is not None and t.amount > 0]
            else:
                print("Reçu standard détecté. Recherche de Débit (montant < 0).")
                filtered_txns = [t for t in unlinked_txns if t.amount is not None and t.amount < 0]
            
            # 2. Matching Multi-Critères avec Pondération
            candidates = []
            
            for t in filtered_txns:
                t_amount = abs(t.amount)
                
                # Montant exact (marge de 0.05)
                if abs(t_amount - target_amount) <= 0.05:
                    score = 1 # Score + (Montant exact uniquement)
                    reasons = ["Score + (Montant exact)"]
                    
                    # Score +++ : Date exacte
                    if extraction.date and t.date == extraction.date:
                        score += 2 # Score +++
                        reasons.append("Score +++ (Date exacte)")
                        
                    # Score ++ : Nom du marchand présent dans fullRawText
                    if extraction.content:
                        # 1. Utilisation du fullRawText : on combine description, notes et fullRawText
                        search_space = (str(t.description or "") + " " + str(t.notes or "") + " " + str(t.fullRawText or "")).lower()
                        ext_content = extraction.content.lower().strip()
                        significant_words = [w for w in ext_content.split() if len(w) >= 4]
                        
                        match_found = False
                        if len(ext_content) > 3 and ext_content in search_space:
                            match_found = True
                        elif significant_words:
                            for word in significant_words:
                                if word in search_space:
                                    match_found = True
                                    break
                                    
                        if match_found:
                            score += 1 # Score ++
                            reasons.append("Score ++ (Marchand dans fullRawText)")
                    
                    # Calcul de la différence de date pour le départage
                    date_diff = 9999
                    if extraction.date and t.date:
                        try:
                            d1 = datetime.strptime(extraction.date, "%Y-%m-%d")
                            d2 = datetime.strptime(t.date, "%Y-%m-%d")
                            date_diff = abs((d1 - d2).days)
                        except:
                            pass
                            
                    candidates.append({
                        "id": t.id,
                        "score": score,
                        "date_diff": date_diff,
                        "reasons": reasons
                    })
            
            if candidates:
                # Tri : Score décroissant, puis différence de jours croissante (proximité de date)
                candidates.sort(key=lambda x: (-x["score"], x["date_diff"]))
                best_match = candidates[0]
                matched_id = best_match["id"]
                print(f"Match trouvé : {matched_id} | Score : {best_match['score']} | Diff jours : {best_match['date_diff']}")
                print(f"Critères de match : {', '.join(best_match['reasons'])}")
            else:
                # 4. Gestion des Transactions "Orphelines" : Pas de correspondance stricte trouvée.
                # Priority Fallback: check in remarks/notes/description if amount is mentioned as text.
                print("Aucun candidat avec montant exact. Recherche par texte (orphelines/montants groupés)...")
                candidates_remarks = []
                for t in unlinked_txns:
                    text_to_search = (str(t.description or "") + " " + str(t.notes or "") + " " + str(t.fullRawText or "")).lower()
                    if str(target_amount) in text_to_search or str(int(target_amount)) in text_to_search:
                        candidates_remarks.append(t)
                
                if len(candidates_remarks) == 1:
                    matched_id = candidates_remarks[0].id
                    print(f"Match de fallback par texte brut pour {matched_id}")
                elif len(candidates_remarks) > 1:
                    for c in candidates_remarks:
                        if extraction.date and c.date == extraction.date:
                            matched_id = c.id
                            print(f"Match de fallback par texte brut + date pour {matched_id}")
                            break
                        
        print(f"Matched transaction: {matched_id}")
        
        return {
            "extracted": extraction.model_dump(),
            "matchedTransactionId": matched_id
        }
    except PayloadTooLargeError as size_err:
        raise HTTPException(status_code=413, detail=str(size_err))
    except InvalidUploadMediaError as media_err:
        raise HTTPException(status_code=400, detail=str(media_err))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=build_safe_500_detail(e, "process-receipt"))

@app.post("/analyze-receipt", dependencies=[Depends(verify_and_rate_limit_ai_user)])
async def analyze_receipt(request: AnalyzeReceiptRequest):
    try:
        decoded_bytes = validate_base64_receipt_payload(request.base64Data, request.mimeType)
        norm_mime = validate_upload_mime(request.mimeType, ALLOWED_RECEIPT_MIMES, decoded_bytes)
        if norm_mime == "application/pdf":
            validate_pdf_page_count(decoded_bytes, MAX_PDF_PAGES, open_pdf_fn=fitz.open)
        clean_b64 = base64.b64encode(decoded_bytes).decode("utf-8")

        flash_llm = get_llm()
        structured_llm = flash_llm.with_structured_output(AnalyzeReceiptResponse)
        
        prompt = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

        Analyze this receipt/invoice.
        Extract:
        1. The date of the transaction (Format YYYY-MM-DD).
        2. The TOTAL amount (Float).
        3. The merchant, store, or vendor name (e.g. 'Migros', 'Coop', 'CFF', 'Swisscom').
        
        If you cannot find one of them, return null for that field.
        """
        
        message = HumanMessage(
            content=[
                {"type": "text", "text": prompt},
                {
                    "type": "image_url", 
                    "image_url": {"url": f"data:{norm_mime};base64,{clean_b64}"}
                }
            ]
        )
        
        _t0 = _time.monotonic()
        result = structured_llm.invoke([message])
        emit_ai_metric(
            endpoint="/analyze-receipt",
            duration_ms=(_time.monotonic() - _t0) * 1000.0,
            model=os.getenv("GEMINI_FLASH_MODEL", "gemini-2.5-flash"),
            extra={
                "has_amount": getattr(result, "amount", None) is not None,
                "has_date": getattr(result, "date", None) is not None,
            },
        )
        return result
    except PayloadTooLargeError as size_err:
        raise HTTPException(status_code=413, detail=str(size_err))
    except InvalidUploadMediaError as media_err:
        raise HTTPException(status_code=400, detail=str(media_err))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=build_safe_500_detail(e, "analyze-receipt"))

@app.post("/chat", dependencies=[Depends(verify_and_rate_limit_ai_user)])
async def chat_agent(request: ChatRequest):
    try:
        # Prepare Context
        txns_summary = f"{len(request.context.transactions)} transactions"
        accounts_summary = f"{len(request.context.accounts)} accounts"
        
        income = sum(t.amount for t in request.context.transactions if t.amount > 0)
        expenses = sum(t.amount for t in request.context.transactions if t.amount < 0)
        
        system_prompt = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

        You are an intelligent accounting assistant for an association.
        You have access to the current financial data:
        {accounts_summary} and {txns_summary}.
        
        Total Income: {income:.2f}
        Total Expenses: {expenses:.2f}
        
        Answer questions about the finances, help categorize items, or explain accounting principles.
        If asked to perform an action (like "create an account"), guide the user on how to do it in the UI.
        """
        
        messages = [SystemMessage(content=system_prompt)]
        
        # Add Sanitized History (AIMessage for assistant/model, untrusted HumanMessage for user, drops client system roles)
        messages.extend(sanitize_chat_history(request.history))
                 
        # Add new user message wrapped as untrusted data
        messages.append(
            HumanMessage(content=wrap_untrusted_data("user_message", request.newMessage, max_chars=8000))
        )
        
        # Use Pro model if available, or fallback to Flash
        model_name = os.getenv("GEMINI_PRO_MODEL", "gemini-3.1-pro-preview")
        if model_name == "gemini-3-pro-preview":
            model_name = "gemini-3.1-pro-preview"
        _t0 = _time.monotonic()
        _fallback_used = False
        _used_model = model_name
        try:
            llm = create_llm(model_name=model_name, temperature=0.7)
            response = llm.invoke(messages)
            text_out = extract_llm_text(response)
            if not text_out:
                raise ValueError("Empty response from Pro LLM")
        except Exception as e_pro:
            print(f"Chat Pro LLM fallback to Flash ({e_pro})")
            _fallback_used = True
            _used_model = os.getenv("GEMINI_FLASH_MODEL", "gemini-2.5-flash")
            flash_llm = get_llm()
            response = flash_llm.invoke(messages)
            text_out = extract_llm_text(response)

        _usage = extract_token_usage(response)
        emit_ai_metric(
            endpoint="/chat",
            duration_ms=(_time.monotonic() - _t0) * 1000.0,
            model=_used_model,
            fallback_used=_fallback_used,
            input_tokens=_usage["input_tokens"],
            output_tokens=_usage["output_tokens"],
        )
        return ChatResponse(response=text_out)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=build_safe_500_detail(e, "chat"))

@app.post("/suggest-category", dependencies=[Depends(verify_and_rate_limit_ai_user)])
async def suggest_category(request: SuggestCategoryRequest):
    try:
        print("--- [Agent: SUGGEST_CATEGORY][INPUT_START] ---")
        print(f"Description length: {len(request.description or '')}")
        print(f"FullRawText length: {len(request.fullRawText) if request.fullRawText else 0}")
        print(f"Accounts Count: {len(request.accounts)}")
        print("--- [Agent: SUGGEST_CATEGORY][INPUT_END] ---")

        # 1. Build Account Map for easy parent lookup
        account_map = {a.id: a for a in request.accounts}

        # 2. Helper to get full path
        def get_account_path(account):
            path = [account.label]
            current = account
            # Walk up the tree (max 3 levels to avoid infinite loops if cycle)
            for _ in range(3):
                if hasattr(current, 'parentId') and current.parentId and current.parentId in account_map:
                    parent = account_map[current.parentId]
                    path.insert(0, parent.label)
                    current = parent
                else:
                    break
            return " > ".join(path)

        # 3. Prepare Context with Path and Description
        accounts_context = []
        for a in request.accounts:
            # Safe attribute access + optional description
            desc = getattr(a, 'description', '')
            full_path = get_account_path(a)
            
            context_entry = {
                "id": a.id, 
                "label": a.label,
                "path": full_path,
                "type": a.type,
                "description": desc,
                "isMembership": getattr(a, 'isMembership', False)
            }
            accounts_context.append(context_entry)
        
        wrapped_desc = wrap_untrusted_data("description", request.description, max_chars=2000)
        wrapped_raw = wrap_untrusted_data("full_raw_text", request.fullRawText or "N/A", max_chars=12000)
        wrapped_fname = wrap_untrusted_data("receipt_file_name", request.receiptFileName or "N/A", max_chars=500)
        wrapped_accounts = wrap_untrusted_data(
            "accounts_list",
            json.dumps([{"id": a.id, "label": a.label, "code": a.code, "type": a.type, "description": a.description, "iaContext": a.iaContext} for a in request.accounts]),
            max_chars=25000,
        )

        prompt = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

        Analyze the transaction:
        - Description (short): {wrapped_desc}
        - Amount: {request.amount or 'N/A'}
        - Full Raw Text: {wrapped_raw}
        - Receipt File Name: {wrapped_fname}
        
        ATTENTION : Les deux champs LES PLUS IMPORTANTS pour ta décision sont 'amount' (signe et valeur) et 'fullRawText' (texte original complet).
        La 'Description' courte n'est qu'un résumé qui peut être trompeur.
        RÈGLES DE SIGNE :
        - Montant positif (> 0) : choisir UNIQUEMENT un compte de Type PRODUIT ou MIXTE.
        - Montant négatif (< 0) : choisir UNIQUEMENT un compte de Type CHARGE ou MIXTE.
        
        Task 1: Select the best matching Account ID from the list below.
        CRITICAL INSTRUCTIONS FOR MATCHING:
        - Use the 'path' field to understand the account hierarchy.
        - The Receipt File Name often contains the vendor or category context (e.g., "Bouffe Etapes").
        - If 'fullRawText' contains a specific name or purpose, use it!
        
        Task 2: Extract 'memberName' if available in 'fullRawText' or 'description'.
        
        Accounts: {wrapped_accounts}
        
        Return a strict JSON object: {{ "accountId": "ID_OR_NULL", "memberName": "EXTRACTED_NAME_OR_NULL" }}
        """
        
        _t0 = _time.monotonic()
        flash_llm = get_llm()
        structured_llm = flash_llm.with_structured_output(SuggestCategoryResponse)
        result = structured_llm.invoke(prompt)
        emit_ai_metric(
            endpoint="/suggest-category",
            duration_ms=(_time.monotonic() - _t0) * 1000.0,
            model=os.getenv("GEMINI_FLASH_MODEL", "gemini-2.5-flash"),
            extra={"matched": result.accountId is not None},
        )
        
        print("--- [Agent: SUGGEST_CATEGORY][OUTPUT_START] ---")
        print(f"Suggested accountId present: {result.accountId is not None}, memberName present: {result.memberName is not None}")
        print("--- [Agent: SUGGEST_CATEGORY][OUTPUT_END] ---")

        return result
    except HTTPException:
        raise
    except Exception as e:
        print(f"Suggest Category Error: {e}")
        # Return empty/null result instead of crashing
        return SuggestCategoryResponse(accountId=None, memberName=None)

# --- AUDIT ENDPOINT ---

class AuditRequest(BaseModel):
    transactions: List[Transaction]
    accounts: List[Account]

@app.post("/audit", dependencies=[Depends(verify_and_rate_limit_ai_user)])
async def audit_ledger_endpoint(request: AuditRequest):
    try:
        # Pre-calc totals
        income = sum(t.amount for t in request.transactions if t.amount > 0)
        expenses = sum(t.amount for t in request.transactions if t.amount < 0)
        balance = income + expenses
        
        # Format data for AI
        txns_text = "\n".join([f"{t.date} | {t.description} | {t.amount} | ID: {t.accountId}" for t in request.transactions])
        accounts_text = "\n".join([f"ID: {a.id} | {a.code} - {a.label} ({a.type})" for a in request.accounts])
        
        wrapped_audit_accounts = wrap_untrusted_data("audit_accounts", accounts_text, max_chars=25000)
        wrapped_audit_txns = wrap_untrusted_data("audit_transactions", txns_text, max_chars=50000)

        prompt = f"""{PROMPT_INJECTION_SYSTEM_GUARD}

        Tu es un Expert Comptable IA certifié. Ta mission est d'auditer la comptabilité de cette association pour la clôture.
        
        DONNÉES FINANCIÈRES :
        ---------------------
        Comptes :
        {wrapped_audit_accounts}
        
        Transactions (Toutes validées) :
        {wrapped_audit_txns}
        
        RÉSUMÉ :
        Total Recettes : {income:.2f}
        Total Dépenses : {expenses:.2f}
        Résultat Net : {balance:.2f}
        
        TA MISSION (Réponds en FORMAT MARKDOWN) :
        1.  **Synthèse Financière** : Rédige un paragraphe professionnel résumant la situation (bénéficiaire ou déficitaire) et les grandes masses.
        2.  **Audit des Anomalies** : Analyse les transactions ligne par ligne. Si tu vois :
            - Des gros montants (> 200) sans description claire.
            - Des dépenses qui semblent bizarres pour une association.
            - Des incohérences de compte (ex: 'Loyer' classé en 'Recettes').
            Lyste-les dans une section "⚠️ Points de Vigilance". Sinon, dis "R.A.S - Comptabilité cohérente".
        3.  **Certification** : Termine par une phrase solennelle : "Je, soussigné l'Assistant IA, certifie la cohérence arithmétique de ces écritures au [Date du Jour]."
        
        Le ton doit être formel, précis et rassurant. Fais une mise en page propre avec des titres.
        """
        
        _t0 = _time.monotonic()
        _fallback_used = False
        _used_model = os.getenv("GEMINI_PRO_MODEL", "gemini-3.1-pro-preview")
        try:
            pro_llm = get_pro_llm()
            response = pro_llm.invoke(prompt)
            report_text = extract_llm_text(response)
            if not report_text:
                raise ValueError("Empty report from Pro LLM")
        except Exception as e_pro:
            print(f"Audit Pro LLM failed ({e_pro}), falling back to Flash LLM...")
            _fallback_used = True
            _used_model = os.getenv("GEMINI_FLASH_MODEL", "gemini-2.5-flash")
            flash_llm = get_llm()
            response = flash_llm.invoke(prompt)
            report_text = extract_llm_text(response)

        _usage = extract_token_usage(response)
        emit_ai_metric(
            endpoint="/audit",
            duration_ms=(_time.monotonic() - _t0) * 1000.0,
            model=_used_model,
            fallback_used=_fallback_used,
            input_tokens=_usage["input_tokens"],
            output_tokens=_usage["output_tokens"],
            extra={"tx_count": len(request.transactions)},
        )
        return {"report": report_text}
    
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=build_safe_500_detail(e, "audit"))


class SendEmailRequest(BaseModel):
    to: List[str]
    subject: str
    text: Optional[str] = ""
    html: Optional[str] = None
    from_name: Optional[str] = None
    reply_to: Optional[str] = None


def _send_smtp_email_sync(
    smtp_user: str,
    smtp_pass: str,
    from_name: str,
    recipients: List[str],
    subject: str,
    text: str,
    html: Optional[str],
    reply_to: Optional[str],
) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{from_name} <{smtp_user}>"
    msg["To"] = ", ".join(recipients)
    if reply_to and "@" in reply_to:
        msg["Reply-To"] = reply_to.strip()

    msg.set_content(text or "")
    if html:
        msg.add_alternative(html, subtype="html")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)


def _log_mail_audit(
    recipients: List[str],
    smtp_user: str,
    from_name: str,
    subject: str,
    text: str,
    html: Optional[str],
    state: str,
    error_msg: Optional[str] = None,
    actor_uid: Optional[str] = None,
) -> None:
    if not db:
        return
    try:
        db.collection("mail").add({
            "to": recipients,
            "from": f"{from_name} <{smtp_user}>",
            "message": {
                "subject": subject,
                "text": text,
                "html": html,
            },
            "delivery": {
                "state": state,
                "error": error_msg,
                "endTime": datetime.utcnow().isoformat() + "Z",
            },
            "actorUid": actor_uid,
            "createdAt": datetime.utcnow().isoformat() + "Z",
        })
    except Exception as log_err:
        print(f"Unable to write server mail audit log: {log_err}")


@app.post("/api/send-email")
async def send_email_endpoint(
    request: SendEmailRequest,
    authorization: Optional[str] = Header(default=None),
    x_mailer_secret: Optional[str] = Header(default=None),
):
    # SEC-04 : Authentification stricte (secret interne dédié OU Firebase ID Token + rôle privilégié)
    actor_key: Optional[str] = None
    actor_uid: Optional[str] = None
    if x_mailer_secret is not None:
        internal_secret = os.getenv("MAILER_INTERNAL_SECRET", "")
        if not verify_mailer_secret(x_mailer_secret, internal_secret):
            raise HTTPException(status_code=401, detail="Invalid internal mailer secret.")
        actor_key = "internal:mailer"
    elif authorization and authorization.startswith("Bearer "):
        token = authorization.split("Bearer ", 1)[1].strip()
        if not token:
            raise HTTPException(status_code=401, detail="Empty Bearer token.")
        if not firebase_admin._apps:
            raise HTTPException(status_code=500, detail="Firebase Admin not initialized on server.")
        try:
            decoded = firebase_auth.verify_id_token(token)
        except Exception as auth_err:
            print(f"Firebase token verification failed: {auth_err}")
            raise HTTPException(status_code=401, detail="Invalid or expired Firebase ID token.")

        uid = decoded.get("uid") or ""
        email = verified_token_email(decoded)
        if not uid:
            raise HTTPException(status_code=401, detail="Invalid Firebase token payload.")
        if not (decoded.get("superAdmin") is True or user_can_send_email(uid, email, _SUPER_ADMIN_EMAILS, db)):
            raise HTTPException(status_code=403, detail="Insufficient permissions to send email.")
        actor_key = f"uid:{uid}"
        actor_uid = uid
    else:
        raise HTTPException(status_code=401, detail="Unauthorized email dispatch request.")

    if not _EMAIL_RATE_LIMITER.allow(actor_key):
        raise HTTPException(status_code=429, detail="Too many email requests. Please retry later.")

    try:
        sanitized = validate_and_sanitize_email_payload(
            to=request.to,
            subject=request.subject,
            text=request.text,
            html=request.html,
            from_name=request.from_name,
            reply_to=request.reply_to,
            default_from_name=os.getenv("SMTP_FROM_NAME", "AssoCompta (Ne pas répondre)"),
        )
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))

    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    if not smtp_user or not smtp_pass:
        raise HTTPException(status_code=500, detail="SMTP credentials not configured on server.")

    try:
        await asyncio.to_thread(
            _send_smtp_email_sync,
            smtp_user,
            smtp_pass,
            sanitized["from_name"],
            sanitized["to"],
            sanitized["subject"],
            sanitized["text"],
            sanitized["html"],
            sanitized["reply_to"],
        )
        _log_mail_audit(
            sanitized["to"],
            smtp_user,
            sanitized["from_name"],
            sanitized["subject"],
            sanitized["text"],
            sanitized["html"],
            "SUCCESS",
            actor_uid=actor_uid,
        )
        return {"status": "sent", "to": sanitized["to"], "from": smtp_user}
    except Exception as e:
        print(f"SMTP send failed: {e}")
        _log_mail_audit(
            sanitized["to"],
            smtp_user,
            sanitized["from_name"],
            sanitized["subject"],
            sanitized["text"],
            sanitized["html"],
            "ERROR",
            error_msg=str(e),
            actor_uid=actor_uid,
        )
        raise HTTPException(status_code=500, detail=build_safe_500_detail(e, "send-email"))


class NotifyInvoicePaymentRequest(BaseModel):
    orgId: str
    comptaId: str
    receiptId: str


@app.post("/api/notify-invoice-payment")
async def notify_invoice_payment_endpoint(
    request: NotifyInvoicePaymentRequest,
    decoded: dict = Depends(verify_firebase_token),
):
    """Notifie immédiatement le(s) caissier(s) par e-mail lors de l'envoi d'une facture à payer (INVOICE_PAYMENT)."""
    uid = (decoded.get("uid") or "").strip()
    email = verified_token_email(decoded)
    if not uid:
        raise HTTPException(status_code=401, detail="Invalid Firebase token payload.")

    if not _EMAIL_RATE_LIMITER.allow(f"uid:{uid}"):
        raise HTTPException(status_code=429, detail="Too many email requests. Please retry later.")

    org_id = (request.orgId or "").strip()
    compta_id = (request.comptaId or "").strip()
    receipt_id = (request.receiptId or "").strip()
    if not (
        is_safe_firestore_segment(org_id)
        and is_safe_firestore_segment(compta_id)
        and is_safe_firestore_segment(receipt_id)
    ):
        raise HTTPException(status_code=400, detail="Invalid organization, compta, or receipt identifier.")

    if not db:
        raise HTTPException(status_code=503, detail="Database unavailable on server.")

    compta_ref = (
        db.collection("organizations")
        .document(org_id)
        .collection("comptabilites")
        .document(compta_id)
    )
    receipt_ref = compta_ref.collection("receipts").document(receipt_id)
    receipt_snap = receipt_ref.get()
    if not getattr(receipt_snap, "exists", False):
        raise HTTPException(status_code=404, detail="Receipt not found.")

    receipt_data = receipt_snap.to_dict() or {}
    if receipt_data.get("expenseType") != "INVOICE_PAYMENT":
        raise HTTPException(status_code=400, detail="Receipt is not marked as INVOICE_PAYMENT.")

    submitted_uid = str(receipt_data.get("submittedByUid") or "").strip()
    is_owner = bool(submitted_uid and submitted_uid == uid)
    is_privileged = decoded.get("superAdmin") is True or user_can_send_email(uid, email, _SUPER_ADMIN_EMAILS, db)
    if not (is_owner or is_privileged):
        raise HTTPException(status_code=403, detail="Insufficient permissions to notify for this invoice.")

    if receipt_data.get("invoiceNotificationSentAt"):
        return {"status": "already_sent"}

    compta_name = compta_id
    try:
        compta_snap = compta_ref.get()
        if getattr(compta_snap, "exists", False):
            c_data = compta_snap.to_dict() or {}
            if c_data.get("name"):
                compta_name = str(c_data["name"]).strip()
    except Exception:
        pass

    fallback_env = os.getenv("FALLBACK_CAISSIER_EMAIL", "").strip()
    fallback_set = {fallback_env.lower()} if fallback_env and "@" in fallback_env else set(_SUPER_ADMIN_EMAILS)
    recipients = resolve_compta_caissier_emails_from_db(db, org_id, compta_id, fallback_emails=fallback_set)
    if not recipients:
        return {"status": "skipped", "reason": "no_recipients"}

    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    if not smtp_user or not smtp_pass:
        raise HTTPException(status_code=500, detail="SMTP credentials not configured on server.")

    email_content = build_invoice_payment_email(
        compta_name=compta_name,
        receipt_data=receipt_data,
        fallback_submitter_name=str(decoded.get("name") or ""),
        fallback_submitter_email=email,
    )

    try:
        sanitized = validate_and_sanitize_email_payload(
            to=recipients,
            subject=email_content["subject"],
            text=email_content["text"],
            html=email_content["html"],
            default_from_name=os.getenv("SMTP_FROM_NAME", "AssoCompta (Ne pas répondre)"),
        )
    except ValueError as val_err:
        raise HTTPException(status_code=400, detail=str(val_err))

    try:
        await asyncio.to_thread(
            _send_smtp_email_sync,
            smtp_user,
            smtp_pass,
            sanitized["from_name"],
            sanitized["to"],
            sanitized["subject"],
            sanitized["text"],
            sanitized["html"],
            sanitized["reply_to"],
        )
        _log_mail_audit(
            sanitized["to"],
            smtp_user,
            sanitized["from_name"],
            sanitized["subject"],
            sanitized["text"],
            sanitized["html"],
            "SUCCESS",
            actor_uid=uid,
        )
        try:
            receipt_ref.update({"invoiceNotificationSentAt": datetime.utcnow().isoformat() + "Z"})
        except Exception:
            pass
        return {"status": "sent", "recipientsCount": len(sanitized["to"])}
    except Exception as e:
        _log_mail_audit(
            sanitized["to"],
            smtp_user,
            sanitized["from_name"],
            sanitized["subject"],
            sanitized["text"],
            sanitized["html"],
            "ERROR",
            error_msg=str(e),
            actor_uid=uid,
        )
        raise HTTPException(status_code=500, detail=build_safe_500_detail(e, "notify-invoice-payment"))
