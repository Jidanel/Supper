# inventaire/views_marchandises.py
# ===================================================================
# VUES - FICHE D'INVENTAIRE DU TRAFIC DES TRANSPORTEURS DE BIENS ET MARCHANDISES
# Même philosophie que les transporteurs de personnes (views_transporteurs.py), SANS agence :
# le regroupement se fait par TYPE DE VÉHICULE et, en option, par CONTENU transporté.
#
# Saisie (agent d'inventaire ou administrateur) : choix de la date -> lignes véhicules -> confirmation -> enregistrement
# Consultation : liste des fiches, liste des véhicules (tri/filtres/export), détail d'une fiche
# Administrateur : modification / suppression d'une fiche, rapprochement et correction des plaques
# Analyses : statistiques, rapport par véhicule (postes traversés, dates, matériel transporté)
#
# Visibilité : l'administrateur voit TOUS les postes ; l'agent d'inventaire ne voit QUE son poste.
# ===================================================================

import csv                                                   # export CSV
import re                                                    # lecture des champs du formulaire
import logging                                               # logs techniques
from collections import defaultdict, OrderedDict             # regroupements
from datetime import timedelta                               # calculs de dates

from django.contrib import messages                          # messages utilisateur
from django.contrib.auth.decorators import login_required    # exige une connexion
from django.core.paginator import Paginator                  # pagination
from django.db import transaction, IntegrityError            # enregistrement atomique
from django.db.models import Count, Max, Min, Q              # agrégats SQL
from django.http import HttpResponse                         # exports
from django.shortcuts import render, redirect, get_object_or_404   # raccourcis
from django.urls import reverse                              # adresses de retour
from django.utils import timezone                            # date du jour
from django.utils.http import url_has_allowed_host_and_scheme   # contrôle des adresses de retour
from django.utils.translation import gettext as _            # textes traduisibles (exécution)
from django.views.decorators.http import require_POST        # POST obligatoire

from inventaire.models_marchandises import (                 # nos modèles
    InventaireMarchandises, DetailVehiculeMarchandises, TypeVehiculeMarchandise, EtatChargement, Chargement)
from inventaire.models_transporteurs import afficher_plaque, normaliser_plaque, poste_programme_pour_transporteurs
from inventaire.views_transporteurs import (                 # outils de permissions déjà utilisés par les personnes
    _est_admin, _peut_saisir, _peut_consulter, _voit_tous_postes, _postes_visibles, _refuser, _nom_utilisateur,
    _lire_date, _suggestions)
from common.utils import log_user_action                     # journalisation

logger = logging.getLogger('supper')

TYPES = list(TypeVehiculeMarchandise.choices)                # [(code, libellé)]
ETATS = list(EtatChargement.choices)
CHARGEMENTS = list(Chargement.choices)
CODES_TYPES = [c for c, _l in TYPES]
CODES_ETATS = [c for c, _l in ETATS]
CODES_CHARGEMENTS = [c for c, _l in CHARGEMENTS]
LIB_TYPE, LIB_ETAT, LIB_CHARG = dict(TYPES), dict(ETATS), dict(CHARGEMENTS)
BASE = 'inventaire/marchandises/'                            # dossier des gabarits


def _lib(dico, code):
    """Libellé lisible d'un code (texte vide si code vide)."""
    return str(dico.get(code, code)) if code else ''


# ===================================================================
# LECTURE ET VALIDATION DU FORMULAIRE DE SAISIE
# Champs : v-<j>-plaque, v-<j>-type, v-<j>-etat, v-<j>-chargement (les lignes retirées ne sont pas envoyées)
# ===================================================================
RE_LIGNE = re.compile(r'^v-(\d+)-(plaque|type|etat|chargement)$')


def lire_lignes(post):
    """Transforme request.POST en liste de lignes [{'index', 'plaque', 'type', 'etat', 'chargement'}] triées."""
    lignes = {}
    for cle in post.keys():
        m = RE_LIGNE.match(cle)
        if m:
            j, champ = int(m.group(1)), m.group(2)
            lignes.setdefault(j, {'index': j, 'plaque': '', 'type': '', 'etat': '', 'chargement': ''})[champ] = post.get(cle, '').strip()
    return [lignes[j] for j in sorted(lignes)]


def valider_lignes(lignes):
    """Valide les lignes. Retourne (propres, erreurs, avertissements). Les lignes entièrement vides sont ignorées."""
    erreurs, avertissements, propres, vues = [], [], [], {}
    for n, v in enumerate([l for l in lignes if any(l[k] for k in ('plaque', 'type', 'etat', 'chargement'))], start=1):
        plaque = afficher_plaque(v['plaque'])
        if not plaque:
            erreurs.append(_("Ligne %(n)s : l'immatriculation est obligatoire.") % {'n': n}); continue
        if len(plaque) > 30:
            erreurs.append(_("Ligne %(n)s : immatriculation trop longue.") % {'n': n}); continue
        if v['type'] not in CODES_TYPES:
            erreurs.append(_("%(p)s : choisissez le type de véhicule.") % {'p': plaque}); continue
        if v['etat'] not in CODES_ETATS:
            erreurs.append(_("%(p)s : indiquez chargé (C) ou à vide (V).") % {'p': plaque}); continue
        chargement = v['chargement'] if v['etat'] == EtatChargement.CHARGE else ''   # à vide : pas de chargement
        if v['etat'] == EtatChargement.CHARGE and chargement not in CODES_CHARGEMENTS:
            erreurs.append(_("%(p)s : choisissez le chargement visible (véhicule chargé).") % {'p': plaque}); continue
        cle = normaliser_plaque(plaque)
        if cle in vues:
            avertissements.append(_("La plaque %(p)s apparaît plusieurs fois (aller/retour ?).") % {'p': plaque})
        vues[cle] = True
        propres.append({'plaque': plaque, 'type': v['type'], 'etat': v['etat'], 'chargement': chargement})
    if not propres and not erreurs:
        erreurs.append(_("Ajoutez au moins un véhicule."))
    return propres, erreurs, avertissements


def totaux(propres):
    """Totaux (type, état, chargement) pour la confirmation et les puces de la saisie."""
    return {
        'total': len(propres),
        'par_type': [(c, l, sum(1 for v in propres if v['type'] == c)) for c, l in TYPES],
        'charges': sum(1 for v in propres if v['etat'] == 'C'), 'vides': sum(1 for v in propres if v['etat'] == 'V'),
        'par_chargement': [(c, l, sum(1 for v in propres if v['chargement'] == c)) for c, l in CHARGEMENTS],
        'lignes': [dict(v, type_libelle=_lib(LIB_TYPE, v['type']), etat_libelle=_lib(LIB_ETAT, v['etat']),
                        chargement_libelle=_lib(LIB_CHARG, v['chargement'])) for v in propres],
    }


def lignes_depuis_fiche(fiche):
    """Recharge une fiche existante sous forme de lignes (modification par l'administrateur)."""
    return [{'index': i, 'plaque': v.plaque, 'type': v.type_vehicule, 'etat': v.etat, 'chargement': v.chargement}
            for i, v in enumerate(fiche.vehicules.all().order_by('numero', 'id'))]


# ===================================================================
# SAISIE : choix de la date -> formulaire -> confirmation -> enregistrement
# ===================================================================

@login_required
def marchandises_choix_date(request):
    """Étape 1 : date (et poste pour l'administrateur ; l'agent a son poste imposé)."""
    user = request.user
    if not _peut_saisir(user):
        return _refuser(request, user, "Choix date marchandises")
    postes = _postes_visibles(user)
    if not postes.exists():
        messages.error(request, _("Aucun poste d'affectation configuré."))
        return redirect('common:dashboard')
    aujourd_hui = timezone.localdate()
    if request.method == 'POST':
        poste = postes.filter(id=request.POST.get('poste') or None).first() if _voit_tous_postes(user) else postes.first()
        jour = _lire_date(request.POST.get('date'))
        if not poste or not jour:
            messages.error(request, _("Choisissez un poste et une date valides."))
        elif jour > aujourd_hui:
            messages.error(request, _("La date ne peut pas être dans le futur."))
        else:
            return redirect('inventaire:marchandises_saisie', poste_id=poste.id, date_str=jour.isoformat())
    return render(request, BASE + 'choix_date.html', {
        'postes': postes, 'choix_poste': _voit_tous_postes(user), 'poste_unique': postes.first(), 'aujourd_hui': aujourd_hui.isoformat()})


@login_required
def marchandises_saisie(request, poste_id, date_str):
    """Une URL, trois moments selon POST 'action' : (GET) formulaire ; 'apercu' confirmation ; 'modifier' retour ; 'confirmer' enregistre."""
    user = request.user
    if not _peut_saisir(user):
        return _refuser(request, user, "Saisie marchandises")
    poste = get_object_or_404(_postes_visibles(user), id=poste_id)
    jour = _lire_date(date_str)
    if not jour or jour > timezone.localdate():
        messages.error(request, _("Date invalide."))
        return redirect('inventaire:marchandises_choix_date')
    est_admin = _est_admin(user)
    programme = poste_programme_pour_transporteurs(poste, jour)   # même règle que les personnes : poste programmé pour l'inventaire
    if not programme and not est_admin:
        log_user_action(user, "Saisie marchandises refusée (poste non programmé)", f"Poste: {poste.nom} | Date: {jour}", request)
        messages.error(request, _("Ce poste n'est pas programmé pour l'inventaire à cette date."))
        return redirect('inventaire:marchandises_choix_date')
    existante = InventaireMarchandises.objects.filter(poste=poste, date=jour).first()
    if existante and not est_admin:                              # fiche validée : lecture seule pour l'agent
        messages.warning(request, _("Cette fiche est validée. Seul un administrateur peut la modifier."))
        return redirect('inventaire:marchandises_detail', pk=existante.pk)
    action = request.POST.get('action') if request.method == 'POST' else None

    def afficher(lignes, erreurs=(), compteur=''):
        lignes = lignes or [{'index': 0, 'plaque': '', 'type': '', 'etat': '', 'chargement': ''}]
        return render(request, BASE + 'saisie.html', {
            'poste': poste, 'date': jour, 'lignes': lignes, 'types': TYPES, 'etats': ETATS, 'chargements': CHARGEMENTS,
            'erreurs': erreurs, 'existante': existante, 'est_admin': est_admin, 'non_programme': not programme,
            'prochaine': max([l['index'] for l in lignes] + [0]) + 1,
            'nom_compteur': compteur})

    if request.method != 'POST':                                 # --- GET ---
        lignes = lignes_depuis_fiche(existante) if existante else []
        compteur = existante.nom_compteur if existante else _nom_utilisateur(user)
        log_user_action(user, "Accès saisie marchandises", f"Poste: {poste.nom} | Date: {jour} | Modification: {bool(existante)}", request)
        return afficher(lignes, compteur=compteur)

    lignes = lire_lignes(request.POST)                           # --- POST ---
    compteur = request.POST.get('nom_compteur', '').strip()[:150]
    if action == 'modifier':
        return afficher(lignes, compteur=compteur)
    propres, erreurs, avertissements = valider_lignes(lignes)
    if erreurs:
        return afficher(lignes, erreurs, compteur)
    if action == 'apercu':                                       # --- confirmation ---
        champs = [(k, v) for k, valeurs in request.POST.lists() if k.startswith('v-') or k == 'nom_compteur' for v in valeurs]
        return render(request, BASE + 'confirmation.html', {
            'poste': poste, 'date': jour, 'resume': totaux(propres), 'avertissements': avertissements,
            'champs_caches': champs, 'existante': existante, 'nom_compteur': compteur})
    if action != 'confirmer':
        return afficher(lignes, compteur=compteur)
    try:                                                         # --- enregistrement (tout ou rien) ---
        with transaction.atomic():
            fiche, cree = InventaireMarchandises.objects.get_or_create(poste=poste, date=jour, defaults={'agent_saisie': user})
            if not cree:
                if not est_admin:
                    raise PermissionError("fiche déjà validée")
                fiche.vehicules.all().delete()                   # l'administrateur remplace les anciennes lignes
                fiche.derniere_modification_par = user
                fiche.date_derniere_modification = timezone.now()
            fiche.nom_compteur = compteur
            fiche.save()
            DetailVehiculeMarchandises.objects.bulk_create([   # bulk_create ne passe pas par save() : on normalise ici
                DetailVehiculeMarchandises(inventaire=fiche, numero=i, plaque=v['plaque'], plaque_normalisee=normaliser_plaque(v['plaque']),
                                           type_vehicule=v['type'], etat=v['etat'], chargement=v['chargement'])
                for i, v in enumerate(propres, start=1)])
    except PermissionError:
        messages.error(request, _("Cette fiche vient d'être validée par un autre utilisateur."))
        return redirect('inventaire:marchandises_liste')
    except IntegrityError:
        messages.error(request, _("Conflit d'enregistrement, veuillez réessayer."))
        return afficher(lignes, compteur=compteur)
    log_user_action(user, "Validation fiche marchandises" if cree else "Modification fiche marchandises",
                    f"Poste: {poste.nom} | Date: {jour} | Véhicules: {len(propres)}", request)
    messages.success(request, _("Fiche enregistrée : %(v)s véhicule(s).") % {'v': len(propres)})
    return redirect('inventaire:marchandises_detail', pk=fiche.pk)


# ===================================================================
# LISTE DES FICHES, DÉTAIL, SUPPRESSION
# ===================================================================

@login_required
def marchandises_liste(request):
    """Liste des fiches (poste + jour) : nombre de véhicules, chargés/à vide, types. Modification/suppression : administrateur."""
    user = request.user
    if not _peut_consulter(user):
        return _refuser(request, user, "Liste marchandises")
    postes = _postes_visibles(user)
    fin = _lire_date(request.GET.get('date_fin'), timezone.localdate())
    debut = _lire_date(request.GET.get('date_debut'), fin - timedelta(days=30))
    poste_id = request.GET.get('poste') if _voit_tous_postes(user) else None
    fiches = InventaireMarchandises.objects.filter(poste__in=postes, date__range=(debut, fin)).select_related('poste', 'agent_saisie')
    if poste_id and poste_id.isdigit():
        fiches = fiches.filter(poste_id=int(poste_id))
    fiches = fiches.annotate(
        n_vehicules=Count('vehicules'),
        n_charges=Count('vehicules', filter=Q(vehicules__etat='C')), n_vides=Count('vehicules', filter=Q(vehicules__etat='V')),
        n_cargo=Count('vehicules', filter=Q(vehicules__type_vehicule='cargo')),
        n_semi=Count('vehicules', filter=Q(vehicules__type_vehicule='semi_remorque')),
        n_citerne=Count('vehicules', filter=Q(vehicules__type_vehicule='citerne')),
        n_benne=Count('vehicules', filter=Q(vehicules__type_vehicule='benne')),
    ).order_by('-date', 'poste__nom')
    page = Paginator(fiches, 30).get_page(request.GET.get('page'))
    for f in page:
        f.saisi_par = _nom_utilisateur(f.agent_saisie)
    parametres = request.GET.copy(); parametres.pop('page', None)
    log_user_action(user, "Consultation liste marchandises", f"Période: {debut} → {fin}", request)
    return render(request, BASE + 'liste.html', {
        'page': page, 'postes': postes, 'choix_poste': _voit_tous_postes(user), 'debut': debut.isoformat(), 'fin': fin.isoformat(),
        'poste_id': poste_id or '', 'qs': parametres.urlencode(), 'est_admin': _est_admin(user), 'types': TYPES})


@login_required
def marchandises_detail(request, pk):
    """Détail d'une fiche : en-tête (poste, date, jour, fiche N°, compteur), lignes et totaux."""
    user = request.user
    if not _peut_consulter(user):
        return _refuser(request, user, "Détail marchandises")
    fiche = get_object_or_404(InventaireMarchandises.objects.select_related('poste', 'agent_saisie'), pk=pk, poste__in=_postes_visibles(user))
    fiche.saisi_par = _nom_utilisateur(fiche.agent_saisie)
    fiche.modifie_par = _nom_utilisateur(fiche.derniere_modification_par)
    lignes = list(fiche.vehicules.all().order_by('numero', 'id'))
    for v in lignes:
        v.type_libelle, v.etat_libelle, v.chargement_libelle = _lib(LIB_TYPE, v.type_vehicule), _lib(LIB_ETAT, v.etat), _lib(LIB_CHARG, v.chargement)
    propres = [{'type': v.type_vehicule, 'etat': v.etat, 'chargement': v.chargement} for v in lignes]
    return render(request, BASE + 'detail.html', {
        'fiche': fiche, 'lignes': lignes, 'resume': totaux([dict(p, plaque='') for p in propres]), 'est_admin': _est_admin(user)})


@login_required
@require_POST
def marchandises_supprimer(request, pk):
    """Suppression d'une fiche (administrateur, après confirmation). La date est libérée et peut être ressaisie."""
    user = request.user
    if not _est_admin(user):
        return _refuser(request, user, "Suppression fiche marchandises", 'inventaire:marchandises_liste')
    if request.POST.get('confirmer') != '1':
        messages.error(request, _("Suppression non confirmée."))
        return redirect('inventaire:marchandises_liste')
    fiche = get_object_or_404(InventaireMarchandises.objects.select_related('poste', 'agent_saisie'), pk=pk, poste__in=_postes_visibles(user))
    resume = f"Poste: {fiche.poste.nom} | Date: {fiche.date} | Véhicules: {fiche.total_vehicules} | Saisi par: {_nom_utilisateur(fiche.agent_saisie)}"
    with transaction.atomic():
        fiche.delete()
    log_user_action(user, "Suppression fiche marchandises", resume, request)
    messages.success(request, _("Fiche du %(d)s supprimée pour %(p)s : la date peut être ressaisie.") % {'d': fiche.date.strftime('%d/%m/%Y'), 'p': fiche.poste.nom})
    return redirect('inventaire:marchandises_liste')


# ===================================================================
# FILTRES COMMUNS (liste des véhicules, statistiques, rapport)
# ===================================================================

def _filtres(request, postes, defaut_jours=30):
    """Lit les filtres GET et retourne (queryset de lignes, dictionnaire de filtres pour les gabarits)."""
    user = request.user
    fin = _lire_date(request.GET.get('date_fin'), timezone.localdate())
    debut = _lire_date(request.GET.get('date_debut'), fin - timedelta(days=defaut_jours))
    f = {'debut': debut.isoformat(), 'fin': fin.isoformat(), 'poste': request.GET.get('poste', ''), 'plaque': request.GET.get('plaque', '').strip(),
         'type': request.GET.get('type', ''), 'etat': request.GET.get('etat', ''), 'chargement': request.GET.get('chargement', '')}
    qs = DetailVehiculeMarchandises.objects.filter(inventaire__poste__in=postes, inventaire__date__range=(debut, fin))
    if _voit_tous_postes(user) and f['poste'].isdigit():
        qs = qs.filter(inventaire__poste_id=int(f['poste']))
    if f['plaque']:
        qs = qs.filter(plaque_normalisee__icontains=normaliser_plaque(f['plaque']))
    if f['type'] in CODES_TYPES:
        qs = qs.filter(type_vehicule=f['type'])
    if f['etat'] in CODES_ETATS:
        qs = qs.filter(etat=f['etat'])
    if f['chargement'] in CODES_CHARGEMENTS:
        qs = qs.filter(chargement=f['chargement'])
    elif f['chargement'] == 'AUCUN':                              # véhicules à vide / sans chargement
        qs = qs.filter(chargement='')
    f['debut_date'], f['fin_date'] = debut, fin
    return qs, f


def _ctx_filtres(request, f, postes):
    """Éléments communs des gabarits de filtres."""
    return {'f': f, 'postes': postes, 'choix_poste': _voit_tous_postes(request.user), 'types': TYPES, 'etats': ETATS, 'chargements': CHARGEMENTS,
            'est_admin': _est_admin(request.user)}


def _xlsx(nom, feuilles):
    """Réponse Excel : feuilles = [(titre, [en-têtes], [lignes])]."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook(); wb.remove(wb.active)
    for titre, entetes, lignes in feuilles:
        ws = wb.create_sheet(titre[:31])
        ws.append(entetes)
        for c in ws[1]:
            c.font = Font(bold=True)
        for l in lignes:
            ws.append(l)
        for i in range(1, len(entetes) + 1):
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = 22
        ws.freeze_panes = 'A2'
    rep = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    rep['Content-Disposition'] = f'attachment; filename="{nom}.xlsx"'
    wb.save(rep)
    return rep


TRIS = {'date': 'inventaire__date', 'poste': 'inventaire__poste__nom', 'plaque': 'plaque_normalisee', 'type': 'type_vehicule',
        'etat': 'etat', 'chargement': 'chargement'}


@login_required
def marchandises_vehicules(request):
    """Liste détaillée des véhicules (une ligne = un passage), filtrable et triable (plaque, contenu, type, poste, date...), exportable."""
    user = request.user
    if not _peut_consulter(user):
        return _refuser(request, user, "Liste véhicules marchandises")
    postes = _postes_visibles(user)
    qs, f = _filtres(request, postes)
    tri = request.GET.get('tri') if request.GET.get('tri') in TRIS else 'date'
    ordre = 'asc' if request.GET.get('ordre') == 'asc' else 'desc'
    champ = TRIS[tri]
    qs = qs.select_related('inventaire__poste').order_by(('' if ordre == 'asc' else '-') + champ, 'plaque_normalisee', '-inventaire__date', 'id')
    export = request.GET.get('export')
    if export in ('csv', 'xlsx'):
        entetes = ['Date', 'Jour', 'Poste', 'Immatriculation', 'Type de véhicule', 'Chargé / à vide', 'Chargement visible']
        lignes = [[v.inventaire.date.strftime('%d/%m/%Y'), v.inventaire.jour_semaine, v.inventaire.poste.nom, v.plaque, _lib(LIB_TYPE, v.type_vehicule),
                   _lib(LIB_ETAT, v.etat), _lib(LIB_CHARG, v.chargement)] for v in qs[:50000]]
        log_user_action(user, "Export véhicules marchandises", f"{export} | {f['debut']} → {f['fin']} | {len(lignes)} lignes", request)
        if export == 'xlsx':
            return _xlsx('vehicules_marchandises', [('Véhicules', entetes, lignes)])
        rep = HttpResponse(content_type='text/csv; charset=utf-8-sig')
        rep['Content-Disposition'] = 'attachment; filename="vehicules_marchandises.csv"'
        w = csv.writer(rep, delimiter=';'); w.writerow(entetes); w.writerows(lignes)
        return rep
    total = qs.count()
    page = Paginator(qs, 50).get_page(request.GET.get('page'))
    for v in page:
        v.type_libelle, v.etat_libelle, v.chargement_libelle = _lib(LIB_TYPE, v.type_vehicule), _lib(LIB_ETAT, v.etat), _lib(LIB_CHARG, v.chargement)
    parametres = request.GET.copy(); parametres.pop('page', None)
    sans_tri = request.GET.copy()
    for k in ('page', 'tri', 'ordre'):
        sans_tri.pop(k, None)
    ctx = _ctx_filtres(request, f, postes)
    ctx.update({'page': page, 'total': total, 'tri': tri, 'ordre': ordre, 'qs': parametres.urlencode(), 'qs_tri': sans_tri.urlencode(),
                'colonnes': [('date', _('Date')), ('poste', _('Poste')), ('plaque', _('Immatriculation')), ('type', _('Type')),
                             ('etat', _('Chargé / à vide')), ('chargement', _('Chargement'))]})
    return render(request, BASE + 'vehicules.html', ctx)


# ===================================================================
# STATISTIQUES
# ===================================================================

@login_required
def marchandises_stats(request):
    """Totaux par poste, par type, par contenu, par état et plaques les plus fréquentes, selon les filtres."""
    user = request.user
    if not _peut_consulter(user):
        return _refuser(request, user, "Statistiques marchandises")
    postes = _postes_visibles(user)
    qs, f = _filtres(request, postes, defaut_jours=30)
    ctx = _ctx_filtres(request, f, postes)
    total = qs.count()
    par_poste = list(qs.values('inventaire__poste__nom').annotate(
        n=Count('id'), charges=Count('id', filter=Q(etat='C')), vides=Count('id', filter=Q(etat='V')),
        jours=Count('inventaire__date', distinct=True), plaques=Count('plaque_normalisee', distinct=True)).order_by('-n', 'inventaire__poste__nom'))
    par_type = [{'code': c, 'libelle': l, 'n': n} for c, l in TYPES for n in [qs.filter(type_vehicule=c).count()]]
    par_chargement = [{'code': c, 'libelle': l, 'n': n} for c, l in CHARGEMENTS for n in [qs.filter(chargement=c).count()]]
    n_vide = qs.filter(etat='V').count()
    croise = []                                                   # type x contenu
    for c, l in TYPES:
        ligne = {'libelle': l, 'cases': [qs.filter(type_vehicule=c, chargement=ch).count() for ch, _l in CHARGEMENTS],
                 'vides': qs.filter(type_vehicule=c, etat='V').count(), 'total': qs.filter(type_vehicule=c).count()}
        croise.append(ligne)
    top = list(qs.values('plaque_normalisee').annotate(
        plaque=Max('plaque'), passages=Count('id'), n_postes=Count('inventaire__poste', distinct=True), dernier=Max('inventaire__date'),
        type=Max('type_vehicule')).order_by('-passages', '-n_postes', 'plaque_normalisee')[:30])
    for t in top:
        t['type_libelle'] = _lib(LIB_TYPE, t['type'])
    ctx.update({'total': total, 'par_poste': par_poste, 'par_type': par_type, 'par_chargement': par_chargement, 'n_vides': n_vide,
                'n_charges': total - n_vide, 'croise': croise, 'top': top, 'chargements_entetes': CHARGEMENTS,
                'est_admin': _est_admin(user)})
    log_user_action(user, "Statistiques marchandises", f"{f['debut']} → {f['fin']}", request)
    return render(request, BASE + 'stats.html', ctx)


# ===================================================================
# RAPPORT PAR VÉHICULE : postes traversés, dates, matériel transporté
# ===================================================================

def _rapport_vehicules(qs, min_postes=1):
    """Regroupe les passages par plaque normalisée. Retourne une liste de dicts triée par nombre de postes décroissant."""
    groupes = OrderedDict()
    for v in qs.select_related('inventaire__poste').order_by('plaque_normalisee', 'inventaire__date', 'inventaire__poste__nom', 'id')[:60000]:
        g = groupes.setdefault(v.plaque_normalisee, {'norm': v.plaque_normalisee, 'plaque': v.plaque, 'passages': [], 'postes': defaultdict(list),
                                                      'types': defaultdict(int), 'materiels': defaultdict(int)})
        d = v.inventaire.date
        g['passages'].append({'date': d, 'jour': v.inventaire.jour_semaine, 'poste': v.inventaire.poste.nom, 'type': _lib(LIB_TYPE, v.type_vehicule),
                              'etat': _lib(LIB_ETAT, v.etat), 'chargement': _lib(LIB_CHARG, v.chargement)})
        g['postes'][v.inventaire.poste.nom].append(d)
        g['types'][v.type_vehicule] += 1
        g['materiels'][_lib(LIB_CHARG, v.chargement) if v.etat == 'C' else _('À vide')] += 1
    lignes = []
    for g in groupes.values():
        dates = [p['date'] for p in g['passages']]
        type_dom = max(g['types'].items(), key=lambda kv: kv[1])[0]
        lignes.append({
            'norm': g['norm'], 'plaque': g['plaque'], 'type': type_dom, 'type_libelle': _lib(LIB_TYPE, type_dom), 'n_passages': len(g['passages']),
            'n_postes': len(g['postes']), 'premier': min(dates), 'dernier': max(dates), 'passages': g['passages'],
            'postes': [(nom, sorted(set(ds))) for nom, ds in sorted(g['postes'].items(), key=lambda kv: min(kv[1]))],
            'materiels': sorted(g['materiels'].items(), key=lambda kv: -kv[1])})
    lignes = [l for l in lignes if l['n_postes'] >= min_postes]
    lignes.sort(key=lambda l: (-l['n_postes'], -l['n_passages'], l['norm']))
    return lignes


@login_required
def marchandises_rapport(request):
    """Rapport sur une période : pour chaque véhicule, nombre de postes traversés, dates et matériel transporté (export Excel, impression)."""
    user = request.user
    if not _peut_consulter(user):
        return _refuser(request, user, "Rapport véhicules marchandises")
    postes = _postes_visibles(user)
    qs, f = _filtres(request, postes, defaut_jours=30)
    min_postes = int(request.GET['min_postes']) if request.GET.get('min_postes', '').isdigit() and int(request.GET['min_postes']) > 0 else 1
    calcule = 'go' in request.GET or request.GET.get('export') == 'xlsx'
    ctx = _ctx_filtres(request, f, postes)
    qs_rapport = request.GET.copy(); qs_rapport.pop('export', None)
    ctx.update({'min_postes': min_postes, 'calcule': calcule, 'retour': request.get_full_path(), 'qs_rapport': qs_rapport.urlencode()})
    if not calcule:
        return render(request, BASE + 'rapport.html', ctx)
    if f['debut_date'] > f['fin_date']:
        messages.error(request, _("La date de début doit précéder la date de fin."))
        return render(request, BASE + 'rapport.html', dict(ctx, calcule=False))
    lignes = _rapport_vehicules(qs, min_postes)
    log_user_action(user, "Rapport véhicules marchandises", f"{f['debut']} → {f['fin']} | Véhicules: {len(lignes)}", request)
    if request.GET.get('export') == 'xlsx':
        synthese = [[l['plaque'], l['type_libelle'], l['n_passages'], l['n_postes'], ' ; '.join(f"{n} ({', '.join(d.strftime('%d/%m') for d in ds)})" for n, ds in l['postes']),
                     l['premier'].strftime('%d/%m/%Y'), l['dernier'].strftime('%d/%m/%Y'), ' ; '.join(f"{m} ×{c}" for m, c in l['materiels'])] for l in lignes]
        detail = [[l['plaque'], p['date'].strftime('%d/%m/%Y'), p['jour'], p['poste'], p['type'], p['etat'], p['chargement']] for l in lignes for p in l['passages']]
        return _xlsx(f"rapport_vehicules_{f['debut']}_{f['fin']}", [
            ('Synthèse', ['Immatriculation', 'Type', 'Passages', 'Postes traversés', 'Postes (dates)', 'Premier passage', 'Dernier passage', 'Matériel transporté'], synthese),
            ('Détail des passages', ['Immatriculation', 'Date', 'Jour', 'Poste', 'Type', 'Chargé / à vide', 'Chargement'], detail)])
    ctx.update({'lignes': lignes[:500], 'n_total': len(lignes), 'tronque': len(lignes) > 500,
                'n_passages': sum(l['n_passages'] for l in lignes), 'n_multi': sum(1 for l in lignes if l['n_postes'] > 1)})
    return render(request, BASE + 'rapport.html', ctx)


# ===================================================================
# RAPPROCHEMENT ET CORRECTION DES PLAQUES (administrateur)
# Le regroupement se fait par TYPE DE VÉHICULE et, en option, par CONTENU transporté (pas par agence).
# ===================================================================

def _scope(qs, type_code, par_contenu, contenu):
    """Restreint des lignes au type (et au contenu si demandé) : c'est le « cadre » où deux plaques sont comparées."""
    qs = qs.filter(type_vehicule=type_code)
    return qs.filter(chargement=contenu) if par_contenu else qs


def _plaques_par_cadre(postes, par_contenu, type_code=None):
    """Retourne {(type, contenu): [plaques]} ; chaque plaque : norm, plaque, passages, postes[(nom, n)], n_postes, premier, dernier."""
    lignes = DetailVehiculeMarchandises.objects.filter(inventaire__poste__in=postes)
    if type_code in CODES_TYPES:
        lignes = lignes.filter(type_vehicule=type_code)
    cle_champs = ['type_vehicule'] + (['chargement'] if par_contenu else [])
    postes_par = defaultdict(list)
    for r in lignes.values(*cle_champs, 'plaque_normalisee', 'inventaire__poste__nom').annotate(n=Count('id')).order_by('inventaire__poste__nom'):
        postes_par[tuple(r[c] for c in cle_champs) + (r['plaque_normalisee'],)].append((r['inventaire__poste__nom'], r['n']))
    resultat = defaultdict(list)
    for r in lignes.values(*cle_champs, 'plaque_normalisee').annotate(
            passages=Count('id'), plaque=Max('plaque'), premier=Min('inventaire__date'), dernier=Max('inventaire__date')).order_by(*cle_champs, 'plaque_normalisee'):
        cadre = (r['type_vehicule'], r['chargement'] if par_contenu else None)
        ps = postes_par[tuple(r[c] for c in cle_champs) + (r['plaque_normalisee'],)]
        resultat[cadre].append({'norm': r['plaque_normalisee'], 'plaque': r['plaque'], 'passages': r['passages'], 'postes': ps, 'n_postes': len(ps),
                                'premier': r['premier'], 'dernier': r['dernier']})
    return resultat


@login_required
def marchandises_rapprochement(request):
    """Page de rapprochement : par type (et contenu en option), suggestions « plaque complète + plaques incomplètes »."""
    user = request.user
    if not _est_admin(user):
        return _refuser(request, user, "Rapprochement plaques marchandises", 'inventaire:marchandises_stats')
    par_contenu = request.GET.get('par_contenu') == '1'
    type_code = request.GET.get('type') if request.GET.get('type') in CODES_TYPES else ''
    cadres = _plaques_par_cadre(_postes_visibles(user), par_contenu, type_code or None)
    resume = []
    for (t, c), plaques in sorted(cadres.items(), key=lambda kv: (CODES_TYPES.index(kv[0][0]), kv[0][1] or '')):
        groupes = _suggestions(plaques)
        resume.append({'type': t, 'type_libelle': _lib(LIB_TYPE, t), 'contenu': c or '', 'contenu_libelle': _lib(LIB_CHARG, c) if c else (_('À vide / sans chargement') if par_contenu else ''),
                       'plaques': plaques, 'groupes': groupes, 'nb_plaques': len(plaques), 'passages': sum(p['passages'] for p in plaques),
                       'nb_candidates': sum(len(g['candidats']) for g in groupes)})
    log_user_action(user, "Rapprochement plaques marchandises", f"Type: {type_code or 'tous'} | Par contenu: {par_contenu}", request)
    return render(request, BASE + 'rapprochement.html', {
        'resume': resume, 'types': TYPES, 'type_code': type_code, 'par_contenu': par_contenu, 'retour': request.get_full_path(),
        'total_groupes': sum(len(r['groupes']) for r in resume)})


@login_required
@require_POST
def marchandises_plaques_fusionner(request):
    """
    Fusionne des plaques SOURCES dans une plaque CIBLE, dans un cadre (type [+ contenu]).
    Sert aux suggestions du rapprochement (cible existante) ET à la correction d'une plaque (cible tapée).
    1er passage : confirmation chiffrée ; 2e passage (confirmer=1) : application.
    """
    user = request.user
    if not _est_admin(user):
        return _refuser(request, user, "Fusion plaques marchandises", 'inventaire:marchandises_stats')
    retour = request.POST.get('retour') or ''
    if not url_has_allowed_host_and_scheme(retour, allowed_hosts={request.get_host()}) or not retour.startswith('/'):
        retour = reverse('inventaire:marchandises_rapprochement')
    type_code = request.POST.get('type')
    par_contenu = request.POST.get('par_contenu') == '1'
    contenu = request.POST.get('contenu', '') if par_contenu else None
    cible_texte = afficher_plaque(request.POST.get('cible'))
    cible = normaliser_plaque(cible_texte)
    sources = sorted({normaliser_plaque(x) for x in request.POST.getlist('sources')} - {cible, ''})
    if type_code not in CODES_TYPES or not sources or len(cible) < 3 or len(cible_texte) > 30:
        messages.error(request, _("Choisissez la plaque à corriger et une plaque cible valide (3 caractères minimum)."))
        return redirect(retour)
    postes = _postes_visibles(user)
    base = _scope(DetailVehiculeMarchandises.objects.filter(inventaire__poste__in=postes), type_code, par_contenu, contenu)
    infos = {}
    for r in base.values('plaque_normalisee').annotate(passages=Count('id'), plaque=Max('plaque')):
        infos[r['plaque_normalisee']] = r
    if any(s not in infos for s in sources):
        messages.error(request, _("Plaque introuvable dans ce type de véhicule."))
        return redirect(retour)
    affichage = infos[cible]['plaque'] if cible in infos else cible_texte        # cible existante : on garde son écriture
    ids = list(base.filter(plaque_normalisee__in=sources).values_list('id', flat=True))
    postes_total = base.filter(plaque_normalisee__in=sources + [cible]).values('inventaire__poste').distinct().count()
    passages_total = len(ids) + (infos[cible]['passages'] if cible in infos else 0)
    if request.POST.get('confirmer') != '1':
        return render(request, BASE + 'fusion_confirmation.html', {
            'type_libelle': _lib(LIB_TYPE, type_code), 'type': type_code, 'par_contenu': par_contenu, 'contenu': contenu or '',
            'contenu_libelle': _lib(LIB_CHARG, contenu) if contenu else '', 'cible': affichage, 'cible_existe': cible in infos,
            'sources': [infos[s] for s in sources], 'sources_norm': sources, 'passages_total': passages_total, 'postes_total': postes_total,
            'n_deplaces': len(ids), 'retour': retour})
    with transaction.atomic():
        DetailVehiculeMarchandises.objects.filter(id__in=ids).update(plaque=affichage, plaque_normalisee=cible)
        if cible in infos:                                                        # même écriture d'affichage pour toute la plaque
            _scope(DetailVehiculeMarchandises.objects.filter(inventaire__poste__in=postes), type_code, par_contenu, contenu).filter(
                plaque_normalisee=cible).update(plaque=affichage)
    log_user_action(user, "Fusion plaques marchandises" if cible in infos else "Correction plaque marchandises",
                    f"Type: {type_code} | {', '.join(sources)} → {cible} | Passages déplacés: {len(ids)} | Postes distincts: {postes_total}", request)
    messages.success(request, _("%(n)s passage(s) déplacé(s) vers « %(p)s » : %(t)s passage(s), %(q)s poste(s) au total.")
                     % {'n': len(ids), 'p': affichage, 't': passages_total, 'q': postes_total})
    return redirect(retour)
