# inventaire/services/objectifs_realise.py
# CALCUL DU « RÉALISÉ » DES OBJECTIFS ANNUELS (péage et pesage).
# Règle : le réalisé pointe d'abord vers les QUITTANCES ; pour les jours non couverts par une quittance, il pointe vers
# les RECETTES SAISIES (péage : recettes déclarées ; pesage : amendes payées) ; sans quittance ni recette, c'est 0.
# La règle s'applique JOUR PAR JOUR : un jour couvert par une quittance (journalière ou décade) compte pour le montant
# de la quittance, un jour non quittancé compte pour sa recette saisie. Un poste partiellement quittancé n'est donc
# jamais « écrasé » par une seule quittance.

import datetime  # Dates
from collections import defaultdict  # Regroupements
from decimal import Decimal  # Montants exacts

from django.utils import timezone  # Passage UTC -> heure locale

ZERO = Decimal('0')  # Zéro décimal


def _jours_couverts(q, annee):
    """Jours de l'année couverts par une quittance (journalière : 1 jour ; décade : sa plage, limitée à l'année)."""
    if q.type_declaration == 'decade':
        if not (q.date_debut_decade and q.date_fin_decade):
            return []
        debut, fin = max(q.date_debut_decade, datetime.date(annee, 1, 1)), min(q.date_fin_decade, datetime.date(annee, 12, 31))
        return [debut + datetime.timedelta(days=i) for i in range((fin - debut).days + 1)] if fin >= debut else []
    return [q.date_recette] if q.date_recette and q.date_recette.year == annee else []


def _fusionner(quittances, recettes_par_poste, annee):
    """quittances : liste de (poste_id, quittance, montant). recettes_par_poste : {poste_id: {jour: montant}}.
    Retourne {poste_id: {'quittance', 'recettes', 'total', 'source', 'nb_quittances'}}."""
    montant_quittance, jours_couverts, nb = defaultdict(lambda: ZERO), defaultdict(set), defaultdict(int)
    for pid, q, montant in quittances:
        jours = _jours_couverts(q, annee)
        if not jours:
            continue  # Quittance sans date exploitable dans l'année : ignorée
        montant_quittance[pid] += montant or ZERO
        jours_couverts[pid].update(jours)
        nb[pid] += 1
    resultat = {}
    for pid in set(montant_quittance) | set(recettes_par_poste):
        non_quittancees = sum((m for j, m in recettes_par_poste.get(pid, {}).items() if j not in jours_couverts[pid]), ZERO)
        q_total = montant_quittance.get(pid, ZERO)
        source = ('mixte' if q_total and non_quittancees else 'quittances' if q_total else 'recettes' if non_quittancees else 'aucune')
        resultat[pid] = {'quittance': q_total, 'recettes': non_quittancees, 'total': q_total + non_quittancees,
                         'source': source, 'nb_quittances': nb.get(pid, 0)}
    return resultat


def realise_peage(annee, poste_ids=None):
    """Réalisé péage par poste pour l'année : {poste_id: {...}}. Postes sans activité : absents (réalisé = 0)."""
    from django.db.models import Q  # Filtres combinés
    from inventaire.models import Quittancement, RecetteJournaliere
    # Quittances dont la recette tombe dans l'année (journalière : date_recette ; décade : plage qui touche l'année)
    q_filtre = Quittancement.objects.filter(Q(type_declaration='journaliere', date_recette__year=annee) |
                               Q(type_declaration='decade', date_debut_decade__year=annee))
    r_filtre = RecetteJournaliere.objects.filter(date__year=annee)
    if poste_ids is not None:
        q_filtre, r_filtre = q_filtre.filter(poste_id__in=poste_ids), r_filtre.filter(poste_id__in=poste_ids)
    quittances = [(q.poste_id, q, q.montant) for q in q_filtre]
    recettes = defaultdict(dict)
    for pid, jour, montant in r_filtre.values_list('poste_id', 'date', 'montant_declare'):
        recettes[pid][jour] = recettes[pid].get(jour, ZERO) + (montant or ZERO)
    return _fusionner(quittances, recettes, annee)


def realise_pesage(annee, station_ids=None):
    """Réalisé pesage par station : quittances, sinon amendes payées (recettes de pesage), sinon 0."""
    from django.db.models import Q
    from inventaire.models_pesage import AmendeEmise, QuittancementPesage, StatutAmende
    q_filtre = QuittancementPesage.objects.filter(Q(type_declaration='journaliere', date_recette__year=annee) |
                                                  Q(type_declaration='decade', date_debut_decade__year=annee))
    a_filtre = AmendeEmise.objects.filter(statut=StatutAmende.PAYE, date_paiement__year=annee)
    if station_ids is not None:
        q_filtre, a_filtre = q_filtre.filter(station_id__in=station_ids), a_filtre.filter(station_id__in=station_ids)
    quittances = [(q.station_id, q, q.montant_quittance) for q in q_filtre]
    recettes = defaultdict(dict)
    for sid, quand, montant in a_filtre.values_list('station_id', 'date_paiement', 'montant_amende'):
        jour = timezone.localtime(quand).date() if hasattr(quand, 'hour') and timezone.is_aware(quand) else (quand.date() if hasattr(quand, 'hour') else quand)
        recettes[sid][jour] = recettes[sid].get(jour, ZERO) + (montant or ZERO)
    return _fusionner(quittances, recettes, annee)


LIBELLES_SOURCE = {'quittances': 'Quittances', 'recettes': 'Recettes saisies', 'mixte': 'Quittances + recettes', 'aucune': '—'}


def lignes_objectifs(type_poste, annee):
    """Tableau complet des objectifs d'une année : une ligne par poste/station actif(ve), avec objectif, réalisé, reste, taux.
    Retourne (lignes, totaux). Utilisé par l'écran de gestion, l'impression et les statistiques globales."""
    from accounts.models import Poste
    postes = list(Poste.objects.filter(is_active=True, type=type_poste).select_related('region').order_by('region__nom', 'nom'))
    ids = [p.pk for p in postes]
    if type_poste == 'peage':
        from inventaire.models import ObjectifAnnuel
        objectifs = {o.poste_id: o.montant_objectif for o in ObjectifAnnuel.objects.filter(annee=annee, poste_id__in=ids)}
        realises = realise_peage(annee, ids)
    else:
        from inventaire.models_pesage import ObjectifAnnuelPesage
        objectifs = {o.station_id: o.montant_objectif for o in ObjectifAnnuelPesage.objects.filter(annee=annee, station_id__in=ids)}
        realises = realise_pesage(annee, ids)
    vide = {'quittance': ZERO, 'recettes': ZERO, 'total': ZERO, 'source': 'aucune', 'nb_quittances': 0}
    lignes = []
    for p in postes:
        objectif = objectifs.get(p.pk, ZERO)
        r = realises.get(p.pk, vide)
        taux = float(r['total'] / objectif * 100) if objectif > 0 else 0.0
        lignes.append({'poste': p, 'objectif': objectif, 'realise': r['total'], 'realise_quittance': r['quittance'],
                       'realise_recettes': r['recettes'], 'source': r['source'], 'source_libelle': LIBELLES_SOURCE[r['source']],
                       'nb_quittances': r['nb_quittances'], 'reste': objectif - r['total'], 'taux': taux})
    total_objectif = sum((l['objectif'] for l in lignes), ZERO)
    total_realise = sum((l['realise'] for l in lignes), ZERO)
    totaux = {'objectif': total_objectif, 'realise': total_realise, 'realise_quittance': sum((l['realise_quittance'] for l in lignes), ZERO),
              'realise_recettes': sum((l['realise_recettes'] for l in lignes), ZERO), 'reste': total_objectif - total_realise,
              'taux': float(total_realise / total_objectif * 100) if total_objectif > 0 else 0.0}
    return lignes, totaux
