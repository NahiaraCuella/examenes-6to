#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Scraper resiliente de precios para supermercados ARG (DIA, COTO, Carrefour)
- Usa Playwright (Chromium headless) para renderizar sitios con JS
- Extrae nombre, precio y URL con un enfoque por capas (JSON‑LD -> DOM genérico -> DOM específico)
- Soporta paginación básica (botón "Siguiente"/rel=next)
- Tolerante a fallos: cada sitio/página se aísla con try/except, loguea y continúa
- Exporta a CSV: Supermercado, Producto, Precio, URL

Requisitos:
  pip install playwright pandas
  playwright install chromium

Uso rápido (ejemplo):
  python scraper_supermercados.py --max-pages 2 --sleep 1.2 \
    --dia "https://www.supermercadosdia.com.ar/busca?ft=leche" \
    --carrefour "https://www.carrefour.com.ar/almacen/lacteos/leches" \
    --coto "https://www.cotodigital3.com.ar/sitios/cdigi/browse?Ntt=leche"

Nota: Las URLs anteriores son sólo ejemplos y pueden cambiar. Pega aquí tus páginas
      de categoría o búsqueda preferidas para cada sitio.
"""

from __future__ import annotations
import argparse
import json
import logging
import re
import sys
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Iterable, List, Optional
from urllib.parse import urljoin, urlparse

import pandas as pd
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# --------------------------- Utilidades ---------------------------

@dataclass
class Product:
    supermercado: str
    producto: str
    precio: float
    url: str

PRICE_RE = re.compile(r"(?:\$\s*)?([0-9]{1,3}(?:[\.,\s][0-9]{3})*|[0-9]+)(?:[\.,]([0-9]{2}))?")


def clean_price(text: str) -> Optional[float]:
    if not text:
        return None
    text = text.replace("\xa0", " ").strip()
    m = PRICE_RE.search(text)
    if not m:
        return None
    whole, cents = m.group(1), m.group(2)
    # Normalizar separadores (miles con punto o espacio; decimales con coma o punto)
    whole = re.sub(r"[\.\s]", "", whole)
    dec = cents or "00"
    try:
        return float(f"{whole}.{dec}")
    except ValueError:
        return None


def absolutize(href: str, base: str) -> str:
    try:
        return urljoin(base, href)
    except Exception:
        return href


# --------------------------- Extractores ---------------------------

def extract_json_ld(page, base_url: str, supermercado: str) -> List[Product]:
    """Extrae productos desde bloques JSON‑LD (@type Product o ItemList)."""
    products: List[Product] = []
    for script in page.query_selector_all("script[type='application/ld+json']"):
        try:
            raw = script.inner_text()
            data = json.loads(raw)
        except Exception:
            continue

        def handle(obj):
            if not obj:
                return
            if isinstance(obj, list):
                for it in obj:
                    handle(it)
                return
            if isinstance(obj, dict):
                t = obj.get("@type") or obj.get("type")
                if isinstance(t, list):
                    t = t[0]
                if t == "Product":
                    name = (obj.get("name") or "").strip()
                    offers = obj.get("offers") or {}
                    price = offers.get("price") if isinstance(offers, dict) else None
                    if price is None and isinstance(offers, list) and offers:
                        price = offers[0].get("price")
                    if isinstance(price, str):
                        price_f = clean_price(price)
                    else:
                        try:
                            price_f = float(price)
                        except Exception:
                            price_f = None
                    url = obj.get("url") or obj.get("@id") or base_url
                    if name and price_f:
                        products.append(Product(supermercado, name, price_f, absolutize(url, base_url)))
                elif t in ("ItemList", "ListItem"):
                    # Estructuras de listas con item/"item"->Product
                    items = obj.get("itemListElement") or obj.get("item") or []
                    if isinstance(items, dict):
                        items = [items]
                    for it in items:
                        if isinstance(it, dict):
                            handle(it.get("item") or it)

        handle(data)
    return dedupe_products(products)


GENERIC_CARD_SELECTORS = [
    "section[class*='product']",
    "article[class*='product']",
    "li[class*='product']",
    "div[class*='product']",
]
NAME_SELECTORS = "h3, h2, a[title], a[class*='name'], span[class*='name']"
PRICE_SELECTORS = "span[class*='price'], div[class*='price'], strong[class*='price'], span[class*='Price']"
LINK_SELECTORS = "a[href]"

# Selectores algo más específicos (VTEX es común en DIA/Carrefour)
VTEX_CARD = "section[class*='product-summary'], article[class*='product-summary']"


def extract_dom(page, base_url: str, supermercado: str) -> List[Product]:
    products: List[Product] = []
    selectors = [VTEX_CARD] + GENERIC_CARD_SELECTORS
    seen_urls = set()

    for card_sel in selectors:
        cards = page.query_selector_all(card_sel)
        for card in cards:
            try:
                name_el = card.query_selector(NAME_SELECTORS)
                price_el = card.query_selector(PRICE_SELECTORS)
                link_el = card.query_selector(LINK_SELECTORS)
                if not (name_el and price_el and link_el):
                    continue
                name = (name_el.inner_text() or "").strip()
                price_text = (price_el.inner_text() or "").strip()
                href = link_el.get_attribute("href") or ""
                url = absolutize(href, base_url)
                price_f = clean_price(price_text)
                if name and price_f and url and url not in seen_urls:
                    products.append(Product(supermercado, name, price_f, url))
                    seen_urls.add(url)
            except Exception:
                continue
    return dedupe_products(products)


def find_next_url(page, base_url: str) -> Optional[str]:
    # Buscar paginación típica
    candidates = [
        "a[rel='next']",
        "a[aria-label*='Siguiente' i]",
        "button[aria-label*='Siguiente' i]",
        "a:has-text('Siguiente')",
        "a:has-text('»')",
        "a:has-text('Next')",
    ]
    for sel in candidates:
        el = page.query_selector(sel)
        if el:
            href = el.get_attribute("href")
            if href and not href.startswith("javascript"):
                return absolutize(href, base_url)
            # Si es botón que dispara JS, intentar hacer clic en el mismo URL (volverá None)
    return None


def dedupe_products(items: Iterable[Product]) -> List[Product]:
    deduped: List[Product] = []
    seen = set()
    for p in items:
        key = (p.supermercado, p.producto.strip().lower(), p.url)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(p)
    return deduped


# --------------------------- Scraper por sitio ---------------------------

class SiteSpec:
    def __init__(self, name: str, urls: List[str]):
        self.name = name
        self.urls = urls

    def scrape(self, page, max_pages: int, sleep_s: float) -> List[Product]:
        all_products: List[Product] = []
        for start_url in self.urls:
            url = start_url
            for page_idx in range(max_pages):
                logging.info(f"[{self.name}] Navegando: {url}")
                try:
                    page.goto(url, wait_until="networkidle", timeout=45_000)
                    # Pequeño descanso para terminar renders perezosos
                    time.sleep(sleep_s)
                except PWTimeout:
                    logging.warning(f"[{self.name}] Timeout cargando {url}")
                    break
                except Exception as e:
                    logging.warning(f"[{self.name}] Error navegando {url}: {e}")
                    break

                # Capa 1: JSON‑LD
                products = extract_json_ld(page, url, self.name)
                # Capa 2: DOM (si hizo falta)
                if len(products) < 6:  # umbral heurístico
                    dom_products = extract_dom(page, url, self.name)
                    # evitar duplicados
                    existing = {(p.producto, p.url) for p in products}
                    for dp in dom_products:
                        if (dp.producto, dp.url) not in existing:
                            products.append(dp)

                logging.info(f"[{self.name}] +{len(products)} productos en página {page_idx+1}")
                all_products.extend(products)

                next_url = find_next_url(page, url)
                if not next_url or next_url == url:
                    break
                url = next_url
                # Respetar al sitio
                time.sleep(max(0.5, sleep_s))
        return dedupe_products(all_products)


# --------------------------- Main ---------------------------

def run(dia_urls: List[str], carrefour_urls: List[str], coto_urls: List[str], max_pages: int, sleep_s: float, out_path: Optional[str]):
    sites = [
        SiteSpec("DIA", dia_urls),
        SiteSpec("Carrefour", carrefour_urls),
        SiteSpec("COTO", coto_urls),
    ]

    records: List[Product] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()

        for site in sites:
            if not site.urls:
                logging.info(f"[{site.name}] Sin URLs provistas, se omite.")
                continue
            try:
                recs = site.scrape(page, max_pages=max_pages, sleep_s=sleep_s)
                records.extend(recs)
            except Exception as e:
                logging.error(f"[{site.name}] Error general: {e}")

        context.close()
        browser.close()

    # A DataFrame
    df = pd.DataFrame([asdict(r) for r in records])
    if df.empty:
        logging.warning("No se extrajeron productos. Revisa las URLs de categoría/búsqueda y selectores.")
    else:
        # Orden y formato
        df = df[["supermercado", "producto", "precio", "url"]]
        df.sort_values(["supermercado", "producto"], inplace=True)

    # Guardar CSV
    if not out_path:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = f"precios_supermercados_{stamp}.csv"
    df.to_csv(out_path, index=False)
    print(f"✅ Listo: {len(df)} filas -> {out_path}")


def parse_args(argv: List[str]):
    p = argparse.ArgumentParser(description="Scraper de precios DIA / COTO / Carrefour (ARG)")
    p.add_argument("--dia", nargs="*", default=[], help="URLs de categoría/búsqueda de DIA")
    p.add_argument("--carrefour", nargs="*", default=[], help="URLs de categoría/búsqueda de Carrefour")
    p.add_argument("--coto", nargs="*", default=[], help="URLs de categoría/búsqueda de COTO")
    p.add_argument("--max-pages", type=int, default=1, help="Páginas a recorrer por URL (paginación)")
    p.add_argument("--sleep", type=float, default=1.0, help="Segundos de espera tras cargar cada página")
    p.add_argument("--out", type=str, default=None, help="Ruta del CSV de salida")
    p.add_argument("--verbose", action="store_true", help="Logs en nivel INFO")
    return p.parse_args(argv)


if __name__ == "__main__":
    args = parse_args(sys.argv[1:])
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(message)s")
    run(
        dia_urls=args.dia,
        carrefour_urls=args.carrefour,
        coto_urls=args.coto,
        max_pages=args.max_pages,
        sleep_s=args.sleep,
        out_path=args.out,
    )
