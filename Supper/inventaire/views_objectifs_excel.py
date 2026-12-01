# inventaire/views_objectifs_excel.py
# IMPORT EXCEL ET IMPRESSION DES OBJECTIFS ANNUELS (péage et pesage).
# - import_objectifs : charge un fichier Excel, affiche une SIMULATION (aucune écriture), puis enregistre après confirmation.
# - imprimer_objectifs : tableau imprimable des objectifs avec le réalisé et le pourcentage de réalisation.

import json  # Sérialisation des lignes de simulation en session
import re  # Nettoyage des libellés
import unicodedata  # Suppression des accents pour le rapprochement des noms
from datetime import date  # Année par défaut
from decimal import Decimal, InvalidOperation  # Montants exacts

from django.contrib import messages  # Messages utilisateur
from django.contrib.auth.decorators import login_required  # Accès authentifié
from django.shortcuts import render, redirect  # Rendu et redirection
from django.urls import reverse  # Résolution des noms d'URL

from accounts.models import Poste  # Postes/stations
from common.permissions import has_permission, is_admin_user  # Contrôle d'accès
from common.utils import log_user_action  # Journalisation
from inventaire.models import ObjectifAnnuel  # Objectifs péage
from inventaire.models_pesage import ObjectifAnnuelPesage  # Objectifs pesage
from inventaire.services.objectifs_realise import lignes_objectifs  # Réalisé hybride

CLE_SESSION = 'import_objectifs_simulation'  # Clé de session de la simulation


def _type_valide(valeur):
    """Normalise le type demandé : 'peage' (défaut) ou 'pesage'."""
    return 'pesage' if valeur == 'pesage' else 'peage'


def _peut_voir(user, type_poste):
    """Droit de consultation (mêmes permissions que les écrans de gestion)."""
    if user.is_superuser or is_admin_user(user):
        return True
    return has_permission(user, 'peut_voir_objectifs_pesage' if type_poste == 'pesage' else 'peut_voir_objectifs_peage')


def _peut_modifier(user, type_poste):
    """Droit de modification (péage : administrateurs ; pesage : paramétrage global)."""
    if type_poste == 'pesage':
        return user.is_superuser or bool(getattr(user, 'peut_parametrage_global', False))
    return user.is_superuser or is_admin_user(user)


def _normaliser(texte):
    """Majuscules, sans accents, sans préfixes courants ni ponctuation : sert au rapprochement des noms."""
    t = unicodedata.normalize('NFD', str(texte or '')).encode('ascii', 'ignore').decode().upper()
    t = re.sub(r'\b(POSTE|STATION|PEAGE|PESAGE|DE|DU|DES|LA|LE|D)\b', ' ', t)  # Mots génériques retirés
    return re.sub(r'[^A-Z0-9]+', '', t)  # Garde lettres et chiffres


def _montant(valeur):
    """Convertit une cellule en Decimal (accepte espaces, virgules) ; None si illisible."""
    if valeur is None or isinstance(valeur, bool):
        return None
    if isinstance(valeur, (int, float, Decimal)):
        return Decimal(str(valeur))
    try:
        return Decimal(re.sub(r'[\s ]', '', str(valeur)).replace(',', '.'))
    except InvalidOperation:
        return None


def _choisir_feuilles(wb, type_poste):
    """Feuilles candidates, de la plus précise à la plus large (le nom de la feuille peut contenir « / », « - », etc.) :
    1) nom avec « objectif » ET le type ; 2) nom avec « objectif » ; 3) toutes les feuilles (la 1re ayant des en-têtes valides sera lue)."""
    mot = 'PESAGE' if type_poste == 'pesage' else 'PEAGE'
    def n(ws):
        return unicodedata.normalize('NFD', ws.title).encode('ascii', 'ignore').decode().upper()
    ordre = [ws for ws in wb.worksheets if 'OBJECTIF' in n(ws) and mot in n(ws)]
    ordre += [ws for ws in wb.worksheets if 'OBJECTIF' in n(ws) and ws not in ordre]
    ordre += [ws for ws in wb.worksheets if ws not in ordre]
    return ordre


def _lire_excel(fichier, type_poste, mois_mot=None):
    """Lit le fichier et renvoie (lignes[{nom, montant}], erreur). Colonne nom : 'Poste/Station' ; montant : 'NOUVEL OBJECTIF'
    (à défaut, une colonne contenant 'objectif')."""
    import openpyxl  # Import local : lib lourde
    try:
        wb = openpyxl.load_workbook(fichier, data_only=True)  # data_only : valeurs calculées des formules
    except Exception as exc:
        return [], f"Fichier Excel illisible : {exc}"
    ws = col_nom = col_montant = ligne_entete = None
    for feuille in _choisir_feuilles(wb, type_poste):  # Première feuille dont les en-têtes sont reconnus
        for i, ligne in enumerate(feuille.iter_rows(min_row=1, max_row=15, values_only=True), start=1):
            cles = [unicodedata.normalize('NFD', str(c or '')).encode('ascii', 'ignore').decode().upper() for c in ligne]
            if sum(1 for c in cles if c) < 2:
                continue  # Titres (1 seule cellule remplie) ignorés : un en-tête a au moins 2 colonnes
            n = next((k for k, c in enumerate(cles) if ('POSTE' in c or 'STATION' in c) and len(c) <= 40), None)
            if n is None:
                continue
            m = None
            if mois_mot:  # Import mensuel : colonne « Objectif <mois> » (ex. OBJECTIF DECEMBRE 2026)
                m = next((k for k, c in enumerate(cles) if 'OBJECTIF' in c and mois_mot in c and 'PART' not in c), None)
                if m is None:
                    continue  # Cette ligne n'est pas l'en-tête cherché
            if m is None and not mois_mot:
                m = next((k for k, c in enumerate(cles) if 'NOUVEL' in c and 'OBJECTIF' in c), None)
            if m is None and not mois_mot:
                m = next((k for k, c in enumerate(cles) if 'OBJECTIF' in c), None)
            if m is not None:
                ws, col_nom, col_montant, ligne_entete = feuille, n, m, i
                break
        if ws is not None:
            break
    if ws is None:
        return [], "En-têtes introuvables : une feuille avec les colonnes « Poste/Station » et « NOUVEL OBJECTIF » est attendue."
    lignes = []
    for ligne in ws.iter_rows(min_row=ligne_entete + 1, values_only=True):
        nom = ligne[col_nom] if len(ligne) > col_nom else None
        if not nom or 'TOTAL' in str(nom).upper():
            continue  # Lignes vides ou de total ignorées
        lignes.append({'nom': str(nom).strip(), 'montant': str(_montant(ligne[col_montant]) if len(ligne) > col_montant and _montant(ligne[col_montant]) is not None else '')})
    return lignes, None


def _trouver_poste(index, nom):
    """Rapprochement tolérant : nom exact, puis sans parenthèses, puis sans suffixe après '@' ou '-', puis inclusion unique."""
    variantes = [nom, re.sub(r'\(.*?\)', ' ', nom), nom.split('@')[0], re.sub(r'\(.*?\)', ' ', nom).split(' - ')[0]]
    for v in variantes:
        if _normaliser(v) in index:
            return index[_normaliser(v)]
    cle = _normaliser(variantes[1])  # Dernier recours : un seul poste dont le nom contient (ou est contenu dans) le nom Excel
    candidats = [p for k, p in index.items() if len(k) >= 4 and len(cle) >= 4 and (k in cle or cle in k)]
    return candidats[0] if len(candidats) == 1 else None


def _rapprocher(lignes, type_poste):
    """Associe chaque ligne Excel à un poste actif du bon type. Retourne (trouvees, ignorees_zero, introuvables)."""
    index = {}
    for p in Poste.objects.filter(is_active=True, type=type_poste):
        index.setdefault(_normaliser(p.nom), p)  # Index nom normalisé -> poste
    trouvees, zeros, introuvables = [], [], []
    for l in lignes:
        montant = Decimal(l['montant']) if l['montant'] not in ('', 'None') else None
        poste = _trouver_poste(index, l['nom'])
        if poste is None:
            introuvables.append(l['nom'])
        elif montant is None or montant <= 0:
            zeros.append(l['nom'])  # Montant nul/absent : non importé (comme l'écran de saisie)
        else:
            trouvees.append({'poste_id': poste.pk, 'nom_excel': l['nom'], 'poste': poste.nom, 'montant': str(montant)})
    return trouvees, zeros, introuvables


def _anciens_montants(type_poste, annee):
    """Objectifs déjà enregistrés : {poste_id: montant}, pour montrer l'écart dans la simulation."""
    if type_poste == 'pesage':
        return {o.station_id: o.montant_objectif for o in ObjectifAnnuelPesage.objects.filter(annee=annee)}
    return {o.poste_id: o.montant_objectif for o in ObjectifAnnuel.objects.filter(annee=annee)}


@login_required
def import_objectifs(request):
    """GET : formulaire. POST fichier : simulation. POST confirmer : enregistrement des objectifs simulés."""
    type_poste = _type_valide(request.POST.get('type') or request.GET.get('type'))  # peage | pesage
    try:
        annee = int(request.POST.get('annee') or request.GET.get('annee') or date.today().year)  # Année cible
    except ValueError:
        annee = date.today().year
    retour = 'inventaire:gestion_objectifs_pesage' if type_poste == 'pesage' else 'inventaire:gestion_objectifs_annuels'
    if not _peut_modifier(request.user, type_poste):
        log_user_action(request.user, "ACCÈS REFUSÉ - Import objectifs", f"Type: {type_poste} | Année: {annee}", request)
        messages.error(request, "Vous n'avez pas la permission d'importer les objectifs.")
        return redirect(f"{reverse(retour)}?annee={annee}")
    contexte = {'type': type_poste, 'annee': annee, 'simulation': None, 'retour': retour}
    if request.method == 'POST' and request.POST.get('confirmer'):
        # --- Étape 2 : enregistrement des lignes simulées (stockées en session) ---
        donnees = request.session.pop(CLE_SESSION, None)
        if not donnees or donnees.get('type') != type_poste or donnees.get('annee') != annee:
            messages.error(request, "Simulation expirée : veuillez recharger le fichier.")
            return redirect(f"{request.path}?type={type_poste}&annee={annee}")
        crees = modifies = 0
        for l in donnees['lignes']:
            if type_poste == 'pesage':
                _, cree = ObjectifAnnuelPesage.objects.update_or_create(
                    station_id=l['poste_id'], annee=annee, defaults={'montant_objectif': Decimal(l['montant']), 'cree_par': request.user})
            else:
                _, cree = ObjectifAnnuel.objects.update_or_create(
                    poste_id=l['poste_id'], annee=annee, defaults={'montant_objectif': Decimal(l['montant']), 'cree_par': request.user})
            crees, modifies = (crees + 1, modifies) if cree else (crees, modifies + 1)
        log_user_action(request.user, "IMPORT_OBJECTIFS_EXCEL", f"Type: {type_poste} | Année: {annee} | {crees} créés, {modifies} modifiés | Fichier: {donnees.get('fichier', '')}", request)
        messages.success(request, f"Import terminé : {crees} objectifs créés, {modifies} modifiés pour {annee}.")
        return redirect(f"{reverse(retour)}?annee={annee}")
    if request.method == 'POST' and request.FILES.get('fichier'):
        # --- Étape 1 : lecture + simulation (aucune écriture en base) ---
        fichier = request.FILES['fichier']
        lignes, erreur = _lire_excel(fichier, type_poste)
        if erreur:
            messages.error(request, erreur)
        else:
            trouvees, zeros, introuvables = _rapprocher(lignes, type_poste)
            anciens = _anciens_montants(type_poste, annee)
            for t in trouvees:
                t['ancien'] = str(anciens.get(t['poste_id'], '0'))  # Montant actuel pour comparaison
            request.session[CLE_SESSION] = {'type': type_poste, 'annee': annee, 'fichier': fichier.name, 'lignes': trouvees}
            contexte['simulation'] = {'trouvees': trouvees, 'zeros': zeros, 'introuvables': introuvables, 'fichier': fichier.name,
                                      'total': sum((Decimal(t['montant']) for t in trouvees), Decimal('0'))}
    return render(request, 'inventaire/import_objectifs.html', contexte)


@login_required
def imprimer_objectifs(request):
    """Tableau imprimable des objectifs d'une année avec réalisé (quittances > recettes > 0) et pourcentage."""
    type_poste = _type_valide(request.GET.get('type'))
    try:
        annee = int(request.GET.get('annee') or date.today().year)
    except ValueError:
        annee = date.today().year
    if not _peut_voir(request.user, type_poste):
        messages.error(request, "Vous n'avez pas la permission de voir les objectifs.")
        return redirect('common:dashboard')
    lignes, totaux = lignes_objectifs(type_poste, annee)
    log_user_action(request.user, "IMPRESSION_OBJECTIFS", f"Type: {type_poste} | Année: {annee}", request)
    from django.utils import timezone  # Date d'édition
    return render(request, 'inventaire/imprimer_objectifs.html', {
        'type': type_poste, 'annee': annee, 'lignes': lignes, 'totaux': totaux, 'date_edition': timezone.localtime(), 'utilisateur': request.user})
