# inventaire/services/suivi_objectifs.py
# ÉTAT DE SUIVI DES RECETTES PAR RAPPORT AUX OBJECTIFS (postes de péage et stations de pesage).
# Règle du réalisé (jour par jour) :
#   - un jour couvert par une QUITTANCE compte pour la quittance (priorité, même si une recette est aussi saisie) ;
#   - un jour sans quittance compte pour la RECETTE saisie (péage : recette déclarée ; pesage : amendes payées) ;
#   - sans quittance ni recette : 0.
# L'objectif d'une période est, au choix :
#   - « mensuel » : somme des objectifs mensuels des mois touchés, au prorata des jours de la période dans chaque mois ;
#   - « annuel »  : objectif annuel au prorata des jours de la période (jours de la période / jours de l'année).

import calendar  # Nombre de jours d'un mois
import datetime  # Dates
from collections import defaultdict  # Regroupements
from decimal import Decimal, ROUND_HALF_UP  # Montants exacts et arrondi

from django.utils import timezone  # Passage UTC -> heure locale

ZERO = Decimal('0')  # Zéro décimal
MOIS_FR = ['janvier', 'février', 'mars', 'avril', 'mai', 'juin', 'juillet', 'août', 'septembre', 'octobre', 'novembre', 'décembre']
LIBELLES_MODE_JOUR = {'quittance': 'Reçu Campost du jour', 'recette': 'Recette du jour', 'estime': 'Estimée (reversement ÷ jours)', 'aucune': '—'}
LIBELLES_SOURCE = {'quittances': 'Reçus Campost', 'recettes': 'Recettes saisies', 'mixte': 'Reçus Campost + recettes', 'aucune': '—'}


def _jours(debut, fin):
    """Liste des jours de [debut, fin] (vide si fin < debut)."""
    return [debut + datetime.timedelta(days=i) for i in range((fin - debut).days + 1)] if fin >= debut else []


def realise_periode(type_poste, debut, fin, poste_ids):
    """Réalisé par poste sur [debut, fin] : {poste_id: {'quittance', 'recettes', 'total', 'source', 'nb_quittances'}}.
    Quittance journalière retenue si sa date de recette est dans la période ; décade si sa dernière journée l'est."""
    from django.db.models import Q  # Filtres combinés
    montant_q, couverts, nb = defaultdict(lambda: ZERO), defaultdict(set), defaultdict(int)
    recettes = defaultdict(dict)
    if type_poste == 'peage':
        from inventaire.models import Quittancement, RecetteJournaliere
        qs = Quittancement.objects.filter(poste_id__in=poste_ids).filter(
            Q(type_declaration='journaliere', date_recette__gte=debut, date_recette__lte=fin) |
            Q(type_declaration='decade', date_fin_decade__gte=debut, date_fin_decade__lte=fin))
        lignes_q = [(q.poste_id, q, q.montant) for q in qs]
        for pid, jour, m in RecetteJournaliere.objects.filter(poste_id__in=poste_ids, date__gte=debut, date__lte=fin).values_list(
                'poste_id', 'date', 'montant_declare'):
            recettes[pid][jour] = recettes[pid].get(jour, ZERO) + (m or ZERO)
    else:
        from inventaire.models_pesage import AmendeEmise, QuittancementPesage, StatutAmende
        qs = QuittancementPesage.objects.filter(station_id__in=poste_ids).filter(
            Q(type_declaration='journaliere', date_recette__gte=debut, date_recette__lte=fin) |
            Q(type_declaration='decade', date_fin_decade__gte=debut, date_fin_decade__lte=fin))
        lignes_q = [(q.station_id, q, q.montant_quittance) for q in qs]
        for sid, quand, m in AmendeEmise.objects.filter(
                statut=StatutAmende.PAYE, station_id__in=poste_ids, date_paiement__date__gte=debut,
                date_paiement__date__lte=fin).values_list('station_id', 'date_paiement', 'montant_amende'):
            jour = timezone.localtime(quand).date() if hasattr(quand, 'hour') and timezone.is_aware(quand) else (quand.date() if hasattr(quand, 'hour') else quand)
            recettes[sid][jour] = recettes[sid].get(jour, ZERO) + (m or ZERO)
    for pid, q, montant in lignes_q:
        if q.type_declaration == 'decade':
            if not (q.date_debut_decade and q.date_fin_decade):
                continue  # Décade sans dates exploitables : ignorée
            jours = _jours(q.date_debut_decade, q.date_fin_decade)
        else:
            jours = [q.date_recette] if q.date_recette else []
        if not jours:
            continue
        montant_q[pid] += montant or ZERO
        couverts[pid].update(jours)
        nb[pid] += 1
    resultat = {}
    for pid in set(montant_q) | set(recettes):
        non_q = sum((m for j, m in recettes.get(pid, {}).items() if j not in couverts[pid] and debut <= j <= fin), ZERO)
        q_total = montant_q.get(pid, ZERO)
        declarees = sum((m for j, m in recettes.get(pid, {}).items() if debut <= j <= fin), ZERO)  # Toutes les recettes saisies de la période
        source = 'mixte' if q_total and non_q else 'quittances' if q_total else 'recettes' if non_q else 'aucune'
        resultat[pid] = {'quittance': q_total, 'recettes': non_q, 'total': q_total + non_q, 'source': source, 'nb_quittances': nb.get(pid, 0),
                         'declarees': declarees, 'ecart': q_total - declarees}  # écart = quittances − recettes déclarées (négatif = manquant)
    return resultat


def _arrondi_500(montant):
    """Arrondit un montant au multiple de 500 F le plus proche (0,5 vers le haut)."""
    return (montant / Decimal('500')).quantize(Decimal('1'), rounding=ROUND_HALF_UP) * Decimal('500')


def realise_jour(type_poste, jour, poste_ids):
    """Réalisation d'UN jour par poste : {poste_id: {'montant', 'mode'}} avec mode 'quittance' | 'recette' | 'estime' | 'aucune'.
    - quittance journalière du jour : son montant ;
    - quittance décade couvrant le jour : la recette saisie de ce jour si elle existe (c'est la part du reversement qui concerne
      le jour), sinon le montant du reversement divisé par le nombre de jours de la décade, arrondi à 500 F ;
    - aucune quittance ne couvre le jour : 0."""
    from django.db.models import Q
    recette = defaultdict(lambda: ZERO)  # Recette saisie du jour par poste
    if type_poste == 'peage':
        from inventaire.models import Quittancement, RecetteJournaliere
        qs = Quittancement.objects.filter(poste_id__in=poste_ids).filter(
            Q(type_declaration='journaliere', date_recette=jour) |
            Q(type_declaration='decade', date_debut_decade__lte=jour, date_fin_decade__gte=jour))
        lignes_q = [(q.poste_id, q, q.montant) for q in qs]
        for pid, m in RecetteJournaliere.objects.filter(poste_id__in=poste_ids, date=jour).values_list('poste_id', 'montant_declare'):
            recette[pid] += m or ZERO
    else:
        from inventaire.models_pesage import AmendeEmise, QuittancementPesage, StatutAmende
        qs = QuittancementPesage.objects.filter(station_id__in=poste_ids).filter(
            Q(type_declaration='journaliere', date_recette=jour) |
            Q(type_declaration='decade', date_debut_decade__lte=jour, date_fin_decade__gte=jour))
        lignes_q = [(q.station_id, q, q.montant_quittance) for q in qs]
        for sid, quand, m in AmendeEmise.objects.filter(statut=StatutAmende.PAYE, station_id__in=poste_ids, date_paiement__date=jour).values_list(
                'station_id', 'date_paiement', 'montant_amende'):
            recette[sid] += m or ZERO
    res = {}
    for pid, q, montant in lignes_q:
        montant = montant or ZERO
        if q.type_declaration == 'decade':
            if recette.get(pid):  # Recette du jour connue : c'est la part du reversement qui revient au jour
                part, mode = recette[pid], 'recette'
            else:  # Sinon : répartition égale sur les jours de la décade
                nb = len(_jours(q.date_debut_decade, q.date_fin_decade)) or 1
                part, mode = _arrondi_500(montant / Decimal(nb)), 'estime'
        else:
            part, mode = montant, 'quittance'
        cur = res.get(pid)
        res[pid] = {'montant': (cur['montant'] if cur else ZERO) + part, 'mode': mode if not cur or cur['mode'] == mode else 'quittance'}
    return res  # Aucune quittance ne couvre le jour : le poste n'apparaît pas (réalisation du jour = 0)


def objectifs_periode(type_poste, debut, fin, poste_ids, base):
    """Objectif de la période par poste : {poste_id: {'objectif', 'mois_sans_objectif': [(annee, mois)]}}.
    base 'mensuel' : objectifs mensuels au prorata des jours ; base 'annuel' : objectif annuel au prorata des jours."""
    from inventaire.models import ObjectifAnnuel
    from inventaire.models_objectifs_mensuels import ObjectifMensuel
    from inventaire.models_pesage import ObjectifAnnuelPesage
    res = {pid: {'objectif': ZERO, 'mois_sans_objectif': []} for pid in poste_ids}
    annees = range(debut.year, fin.year + 1)
    if base == 'annuel':
        if type_poste == 'peage':
            objs = {(o.poste_id, o.annee): o.montant_objectif for o in ObjectifAnnuel.objects.filter(poste_id__in=poste_ids, annee__in=annees)}
        else:
            objs = {(o.station_id, o.annee): o.montant_objectif for o in ObjectifAnnuelPesage.objects.filter(station_id__in=poste_ids, annee__in=annees)}
        for a in annees:
            d, f = max(debut, datetime.date(a, 1, 1)), min(fin, datetime.date(a, 12, 31))
            part = Decimal(len(_jours(d, f))) / Decimal(366 if calendar.isleap(a) else 365)
            for pid in poste_ids:
                res[pid]['objectif'] += objs.get((pid, a), ZERO) * part
        return res
    objs = {(o.poste_id, o.annee, o.mois): o.montant_objectif for o in ObjectifMensuel.objects.filter(poste_id__in=poste_ids, annee__in=annees)}
    a, m = debut.year, debut.month
    while (a, m) <= (fin.year, fin.month):
        nb_mois = calendar.monthrange(a, m)[1]
        d, f = max(debut, datetime.date(a, m, 1)), min(fin, datetime.date(a, m, nb_mois))
        part = Decimal(len(_jours(d, f))) / Decimal(nb_mois)
        for pid in poste_ids:
            if (pid, a, m) in objs:
                res[pid]['objectif'] += objs[(pid, a, m)] * part
            else:
                res[pid]['mois_sans_objectif'].append((a, m))
        a, m = (a + 1, 1) if m == 12 else (a, m + 1)
    return res


def _taux(realise, objectif):
    """Taux de réalisation en % (0 si pas d'objectif)."""
    return float(realise / objectif * 100) if objectif and objectif > 0 else 0.0


def _total(lignes):
    """Totaux d'un ensemble de lignes."""
    obj = sum((l['objectif'] for l in lignes), ZERO)
    rea = sum((l['realise'] for l in lignes), ZERO)
    return {'objectif': obj, 'realise': rea, 'realise_quittance': sum((l['realise_quittance'] for l in lignes), ZERO),
            'realise_recettes': sum((l['realise_recettes'] for l in lignes), ZERO),
            'recettes_declarees': sum((l['recettes_declarees'] for l in lignes), ZERO), 'ecart_reversement': sum((l['ecart_reversement'] for l in lignes), ZERO), 'realise_jour': sum((l['realise_jour'] for l in lignes), ZERO), 'reste': obj - rea, 'taux': _taux(rea, obj),
            'objectif_annuel': sum((l['objectif_annuel'] for l in lignes), ZERO),
            'realise_annee': sum((l['realise_annee'] for l in lignes), ZERO),
            'taux_annuel': _taux(sum((l['realise_annee'] for l in lignes), ZERO), sum((l['objectif_annuel'] for l in lignes), ZERO)),
            'nb': len(lignes), 'nb_atteints': sum(1 for l in lignes if l['objectif'] > 0 and l['realise'] >= l['objectif']),
            'nb_sans_objectif': sum(1 for l in lignes if not l['objectif'] or l['objectif'] <= 0)}


def etat_suivi(postes, debut, fin, base, jour=None):
    """État de suivi pour une liste de postes (péage et/ou pesage) sur [debut, fin].
    Retourne {'lignes': [...], 'par_type': {type: totaux}, 'total': totaux}. Chaque ligne : objectif de la période, réalisé
    (quittances + recettes), reste, taux, objectif annuel, réalisé depuis le 1er janvier (de l'année de fin), taux annuel."""
    jour = jour or fin  # Jour de référence de la « réalisation du jour »
    debut_annee = datetime.date(fin.year, 1, 1)
    lignes = []
    for type_poste in ('peage', 'pesage'):
        sel = [p for p in postes if p.type == type_poste]
        if not sel:
            continue
        ids = [p.pk for p in sel]
        rea = realise_periode(type_poste, debut, fin, ids)
        rea_an = realise_periode(type_poste, debut_annee, fin, ids)
        rj = realise_jour(type_poste, jour, ids)
        obj = objectifs_periode(type_poste, debut, fin, ids, base)
        obj_an = objectifs_periode(type_poste, debut_annee, datetime.date(fin.year, 12, 31), ids, 'annuel')
        vide = {'quittance': ZERO, 'recettes': ZERO, 'total': ZERO, 'source': 'aucune', 'nb_quittances': 0, 'declarees': ZERO, 'ecart': ZERO}
        for p in sel:
            r = rea.get(p.pk, vide)
            o = obj[p.pk]['objectif']
            oa = obj_an[p.pk]['objectif'].quantize(Decimal('1')) if obj_an[p.pk]['objectif'] else ZERO
            ra = rea_an.get(p.pk, vide)['total']
            lignes.append({
                'realise_jour': rj.get(p.pk, {'montant': ZERO})['montant'], 'mode_jour': rj.get(p.pk, {'mode': 'aucune'})['mode'],
                'mode_jour_libelle': LIBELLES_MODE_JOUR[rj.get(p.pk, {'mode': 'aucune'})['mode']],
                'poste': p, 'type': type_poste, 'region': getattr(p.region, 'nom', '') or '',
                'objectif': o.quantize(Decimal('1')), 'realise': r['total'], 'realise_quittance': r['quittance'],
                'realise_recettes': r['recettes'], 'recettes_declarees': r['declarees'], 'ecart_reversement': r['ecart'], 'source': r['source'], 'source_libelle': LIBELLES_SOURCE[r['source']],
                'nb_quittances': r['nb_quittances'], 'reste': o.quantize(Decimal('1')) - r['total'], 'taux': _taux(r['total'], o),
                'objectif_annuel': oa, 'realise_annee': ra, 'taux_annuel': _taux(ra, oa),
                'mois_sans_objectif': obj[p.pk]['mois_sans_objectif']})
    lignes.sort(key=lambda l: (l['type'], l['region'], l['poste'].nom))
    return {'lignes': lignes,
            'par_type': {t: _total([l for l in lignes if l['type'] == t]) for t in ('peage', 'pesage') if any(l['type'] == t for l in lignes)},
            'total': _total(lignes)}
