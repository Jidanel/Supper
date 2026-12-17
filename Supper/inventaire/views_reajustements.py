# inventaire/views_reajustements.py
# ===================================================================
# RÉAJUSTEMENTS ET SUPPLÉMENTS DE COMMANDES DE TICKETS
#  - Réajuster une commande : recharge les quantités (carnets) par poste, permet de les modifier,
#    puis enregistre un historique (avant/après) avec un titre manuel (« 1er réajustement de la 4e commande »).
#  - Ajouter un supplément : sous-commande rattachée à une commande principale (ex. 500 carnets en plus des 1000).
#  - Affecter une commande existante comme supplément d'une autre (et la détacher si besoin).
# Les livraisons déjà faites sont toujours conservées (on travaille sur les mêmes lignes DetailCommandePoste).
# ===================================================================

import logging                                                       # journal technique
from decimal import Decimal                                          # montants exacts

from django.contrib import messages                                  # messages utilisateur
from django.contrib.auth.decorators import login_required            # connexion obligatoire
from django.db import transaction                                    # opérations atomiques
from django.db.models import Max, Sum                                # agrégats
from django.shortcuts import render, redirect, get_object_or_404     # utilitaires de vues
from django.views.decorators.http import require_POST                # POST uniquement

from accounts.models import Poste                                    # postes de péage
from common.utils import log_user_action                             # journalisation des actions
from inventaire.models_commandes import (                            # modèles du module commandes
    CommandeTickets, DetailCommandePoste, ReajustementCommande,
)
from inventaire.views_commandes import (                             # réutilisation des règles existantes
    peut_administrer_commandes, obtenir_couleur_poste, classer_postes_par_rendement,
)

logger = logging.getLogger(__name__)                                 # logger du module

PRIX_CARNET = 50000                                                  # 1 carnet = 100 tickets x 500 FCFA


def _refuser(request):
    """Message standard de refus + redirection vers la liste."""
    messages.error(request, "Vous n'avez pas la permission d'effectuer cette opération.")
    return redirect('inventaire:liste_commandes')


def _entier(valeur, defaut=0):
    """Convertit une saisie en entier positif (défaut si vide ou invalide)."""
    try:
        return max(0, int(str(valeur).strip()))
    except (ValueError, TypeError):
        return defaut


def _appliquer_carnets(detail, carnets):
    """Met à jour un détail avec un nouveau nombre de carnets (montant/tickets recalculés, QR régénéré)."""
    detail.montant_commande = Decimal(carnets * PRIX_CARNET)          # montant = carnets x 50 000
    detail.nombre_tickets = carnets * 100                             # 100 tickets par carnet
    detail.nombre_carnets = carnets                                   # nouvelle quantité
    detail.qr_data = detail._generer_qr_data()                        # QR à jour avec la nouvelle quantité
    detail.save()                                                     # save() recalcule hash et état « complet »


def _total_carnets(commande):
    """Somme des carnets commandés d'une commande."""
    return commande.details.aggregate(t=Sum('nombre_carnets'))['t'] or 0


# ===================================================================
# 1) RÉAJUSTER UNE COMMANDE
# ===================================================================
@login_required
def reajuster_commande(request, commande_id):
    """Affiche les quantités actuelles par poste, les fait modifier, puis enregistre le réajustement."""
    user = request.user
    if not peut_administrer_commandes(user):
        return _refuser(request)

    commande = get_object_or_404(
        CommandeTickets.objects.select_related('commande_parent').prefetch_related('reajustements'),
        id=commande_id)
    if commande.statut == 'annulee':
        messages.error(request, "Une commande annulée ne peut pas être réajustée.")
        return redirect('inventaire:detail_commande', commande_id=commande.id)

    numero = commande.nombre_reajustements + 1                        # n° du réajustement à créer
    titre_auto = commande.titre_reajustement_auto(numero)             # ex. « 1er réajustement de la 4e commande »
    details = list(commande.details.select_related('poste', 'poste__region').order_by('poste__region__nom', 'poste__nom'))
    erreurs = []                                                      # erreurs de validation à afficher

    if request.method == 'POST':
        titre_saisi = (request.POST.get('titre') or '').strip()       # titre manuel éventuel
        motif = (request.POST.get('motif') or '').strip()             # motif libre
        nouveaux = {}                                                 # detail.id -> nouveau nombre de carnets
        for d in details:
            brut = request.POST.get(f'carnets_{d.id}')                # valeur saisie pour ce poste
            val = _entier(brut, defaut=d.nombre_carnets or 0)
            if val < (d.carnets_livres or 0):                         # on ne descend pas sous le déjà livré
                erreurs.append(f"{d.poste.nom} : {val} carnet(s) est inférieur aux {d.carnets_livres} déjà livré(s).")
            nouveaux[d.id] = val
        changes = [d for d in details if nouveaux[d.id] != (d.nombre_carnets or 0)]
        if not changes and not erreurs:
            erreurs.append("Aucune quantité n'a été modifiée : modifiez au moins un poste.")
        if not erreurs:
            try:
                with transaction.atomic():
                    avant = _total_carnets(commande)                  # total avant réajustement
                    lignes = []                                       # snapshot avant/après
                    for d in changes:
                        lignes.append({'poste_id': d.poste_id, 'poste': d.poste.nom,
                                       'avant': d.nombre_carnets or 0, 'apres': nouveaux[d.id],
                                       'livres': d.carnets_livres or 0})
                        if nouveaux[d.id] == 0 and (d.carnets_livres or 0) == 0:
                            d.delete()                                # quantité 0 sans livraison : poste retiré
                        else:
                            _appliquer_carnets(d, nouveaux[d.id])
                    commande.recalculer_totaux()                      # totaux de la commande
                    apres = _total_carnets(commande)
                    titre = '' if titre_saisi in ('', titre_auto) else titre_saisi   # vide = titre automatique
                    reaj = ReajustementCommande.objects.create(
                        commande=commande, numero=numero, titre=titre, motif=motif,
                        carnets_avant=avant, carnets_apres=apres, lignes=lignes, cree_par=user)
                    commande.nombre_reajustements = numero
                    # une commande « complétée » qui reçoit des carnets en plus redevient « en cours »
                    if commande.statut == 'completee' and any(
                            (x.carnets_livres or 0) < (x.nombre_carnets or 0) for x in commande.details.all()):
                        commande.statut = 'en_cours'
                    commande.save(update_fields=['nombre_reajustements', 'statut'])
                    log_user_action(user, "Réajustement commande",
                                    f"{reaj.titre_affiche} ({commande.exercice}) : {avant} -> {apres} carnets, {len(lignes)} poste(s) modifié(s)",
                                    request)
                messages.success(request, f"✅ {reaj.titre_affiche} enregistré : {avant} → {apres} carnets.")
                return redirect('inventaire:detail_commande', commande_id=commande.id)
            except Exception as e:                                    # erreur inattendue : on reste sur la page
                logger.error("Erreur réajustement commande: %s", e, exc_info=True)
                erreurs.append(f"Erreur lors de l'enregistrement : {e}")
        # en cas d'erreur, on réaffiche les valeurs saisies
        for d in details:
            d.saisie = nouveaux.get(d.id, d.nombre_carnets)
        titre_form, motif_form = titre_saisi or titre_auto, motif
    else:
        for d in details:
            d.saisie = d.nombre_carnets                               # pré-rempli avec la base de données
        titre_form, motif_form = titre_auto, ''

    return render(request, 'inventaire/commandes/reajuster_commande.html', {
        'commande': commande, 'details': details, 'numero': numero, 'titre_form': titre_form,
        'motif_form': motif_form, 'erreurs': erreurs, 'total_actuel': sum(d.nombre_carnets or 0 for d in details),
        'reajustements': commande.reajustements.all().order_by('numero'),
        'title': f"Réajuster - {commande.libelle_affichage}"})


# ===================================================================
# 2) AJOUTER UN SUPPLÉMENT (sous-commande)
# ===================================================================
@login_required
def creer_supplement(request, commande_id):
    """Crée une sous-commande (supplément) rattachée à la commande principale choisie."""
    user = request.user
    if not peut_administrer_commandes(user):
        return _refuser(request)
    parent = get_object_or_404(CommandeTickets.objects.prefetch_related('reajustements'), id=commande_id)
    if parent.est_supplement:
        messages.error(request, "Un supplément ne peut pas avoir de supplément : ajoutez-le à la commande principale.")
        return redirect('inventaire:detail_commande', commande_id=parent.id)
    if parent.statut == 'annulee':
        messages.error(request, "Impossible d'ajouter un supplément à une commande annulée.")
        return redirect('inventaire:detail_commande', commande_id=parent.id)

    numero_supp = (parent.supplements.aggregate(m=Max('numero_supplement'))['m'] or 0) + 1   # prochain n°
    postes = classer_postes_par_rendement(Poste.objects.filter(is_active=True, type='peage').select_related('region'))   # régions puis rendement décroissant
    actuels = {d.poste_id: d.nombre_carnets for d in parent.details.all()}   # quantités de la principale (aide au calcul)
    erreurs, saisies = [], {}

    if request.method == 'POST':
        for p in postes:
            v = _entier(request.POST.get(f'carnets_{p.id}'))
            if v > 0:
                saisies[p.id] = v
        description = (request.POST.get('description') or '').strip()
        if not saisies:
            erreurs.append("Saisissez au moins un poste avec un nombre de carnets supérieur à 0.")
        else:
            try:
                with transaction.atomic():
                    # statut : le supplément suit la commande principale (une principale brouillon reste brouillon)
                    statut = 'brouillon' if parent.statut == 'brouillon' else 'validee'
                    supp = CommandeTickets(
                        numero_commande=parent.numero_commande, exercice=parent.exercice,
                        type_periode=parent.type_periode, mois=parent.mois, trimestre=parent.trimestre,
                        semestre=parent.semestre, statut=statut, description=description,
                        commande_parent=parent, numero_supplement=numero_supp, cree_par=user)
                    supp.titre = f"{supp.libelle_base[0].upper() + supp.libelle_base[1:]} — année {parent.exercice}"
                    supp.save()
                    for ordre, (pid, c) in enumerate(sorted(saisies.items()), start=1):
                        poste = next(p for p in postes if p.id == pid)
                        DetailCommandePoste.objects.create(
                            commande=supp, poste=poste, numero_ordre=ordre,
                            montant_commande=Decimal(c * PRIX_CARNET), nombre_tickets=c * 100, nombre_carnets=c,
                            couleur_tickets=obtenir_couleur_poste(poste))
                    supp.recalculer_totaux()
                    log_user_action(user, "Création supplément commande",
                                    f"{supp.libelle_base} ({parent.exercice}) : {len(saisies)} poste(s), {supp.nombre_carnets_total} carnets",
                                    request)
                messages.success(request, f"✅ {supp.libelle_affichage} créé : {len(saisies)} poste(s), {supp.nombre_carnets_total} carnets.")
                return redirect('inventaire:detail_commande', commande_id=supp.id)
            except Exception as e:
                logger.error("Erreur création supplément: %s", e, exc_info=True)
                erreurs.append(f"Erreur lors de l'enregistrement : {e}")
    # lignes d'affichage (valeurs saisies conservées en cas d'erreur)
    lignes = [{'poste': p, 'region': p.region.nom if p.region else 'Sans région',
               'principale': actuels.get(p.id, 0), 'saisie': saisies.get(p.id, ''), 'rend': p.rendement_txt} for p in postes]
    return render(request, 'inventaire/commandes/creer_supplement.html', {
        'parent': parent, 'numero_supp': numero_supp, 'lignes': lignes, 'erreurs': erreurs,
        'libelle_supp': f"{CommandeTickets._ord_masc(numero_supp)} supplément de la {CommandeTickets._ord_fem(parent.numero_commande)} commande",
        'total_principale': sum(actuels.values()), 'title': f"Ajouter un supplément - {parent.libelle_affichage}"})


# ===================================================================
# 3) AFFECTER UNE COMMANDE EXISTANTE COMME SUPPLÉMENT D'UNE AUTRE
# ===================================================================
def _rattacher(enfant, parent):
    """Rattache `enfant` comme supplément de `parent`. Retourne un message d'erreur ou None."""
    if enfant.id == parent.id:
        return "Une commande ne peut pas être son propre supplément."
    if enfant.exercice != parent.exercice:
        return "Les deux commandes doivent appartenir au même exercice."
    if parent.est_supplement:
        return f"« {parent.libelle_base} » est déjà un supplément : choisissez une commande principale."
    if enfant.est_supplement:
        return f"« {enfant.libelle_base} » est déjà un supplément : détachez-le d'abord."
    if enfant.supplements.exists():
        return "Cette commande a elle-même des suppléments : elle ne peut pas devenir un supplément."
    if parent.statut == 'annulee' or enfant.statut == 'annulee':
        return "Une commande annulée ne peut pas être rattachée."
    with transaction.atomic():
        enfant.numero_origine = enfant.numero_commande                # pour pouvoir détacher plus tard
        enfant.numero_commande = parent.numero_commande               # un supplément porte le n° de sa principale
        enfant.commande_parent = parent
        enfant.numero_supplement = (parent.supplements.aggregate(m=Max('numero_supplement'))['m'] or 0) + 1
        enfant.titre = f"{enfant.libelle_base[0].upper() + enfant.libelle_base[1:]} — année {enfant.exercice}"
        enfant.save()
    return None


@login_required
def affecter_supplement(request, commande_id, sens):
    """
    sens = 'enfant' : la commande ouverte devient un supplément -> on choisit sa commande principale.
    sens = 'parent' : la commande ouverte est la principale   -> on choisit la commande à rattacher.
    """
    user = request.user
    if not peut_administrer_commandes(user):
        return _refuser(request)
    courante = get_object_or_404(CommandeTickets.objects.prefetch_related('reajustements'), id=commande_id)
    base = CommandeTickets.objects.filter(exercice=courante.exercice, commande_parent__isnull=True).exclude(id=courante.id)
    if sens == 'enfant':                                              # candidates : commandes principales du même exercice
        candidats = base.exclude(statut='annulee')
    else:                                                             # candidates : commandes sans suppléments, non rattachées
        candidats = base.filter(supplements__isnull=True).exclude(statut='annulee')
    candidats = list(candidats.prefetch_related('reajustements').order_by('numero_commande'))

    if request.method == 'POST':
        autre = next((c for c in candidats if str(c.id) == request.POST.get('autre')), None)
        if not autre:
            messages.error(request, "Sélectionnez une commande dans la liste.")
        else:
            enfant, parent = (courante, autre) if sens == 'enfant' else (autre, courante)
            libelle_avant = enfant.libelle_base
            erreur = _rattacher(enfant, parent)
            if erreur:
                messages.error(request, erreur)
            else:
                log_user_action(user, "Affectation supplément commande",
                                f"{libelle_avant} devient « {enfant.libelle_base} » ({enfant.exercice})", request)
                messages.success(request, f"✅ « {libelle_avant} » est maintenant le {enfant.libelle_base}.")
                return redirect('inventaire:detail_commande', commande_id=parent.id)
    return render(request, 'inventaire/commandes/affecter_supplement.html', {
        'courante': courante, 'candidats': candidats, 'sens': sens,
        'title': "Affecter comme supplément" if sens == 'enfant' else "Rattacher une commande comme supplément"})


@login_required
@require_POST
def detacher_supplement(request, commande_id):
    """Détache un supplément : la commande retrouve son numéro d'origine (si ce numéro est libre)."""
    user = request.user
    if not peut_administrer_commandes(user):
        return _refuser(request)
    supp = get_object_or_404(CommandeTickets.objects.select_related('commande_parent'), id=commande_id)
    if not supp.est_supplement:
        messages.error(request, "Cette commande n'est pas un supplément.")
        return redirect('inventaire:detail_commande', commande_id=supp.id)
    if not supp.numero_origine:
        messages.error(request, "Ce supplément a été créé comme supplément : il ne peut pas être détaché (supprimez-le si besoin).")
        return redirect('inventaire:detail_commande', commande_id=supp.id)
    if CommandeTickets.objects.filter(exercice=supp.exercice, numero_commande=supp.numero_origine,
                                      commande_parent__isnull=True).exclude(id=supp.id).exists():
        messages.error(request, f"Le n° {supp.numero_origine} est déjà utilisé par une autre commande de {supp.exercice} : détachement impossible.")
        return redirect('inventaire:detail_commande', commande_id=supp.id)
    libelle, parent_id = supp.libelle_base, supp.commande_parent_id
    with transaction.atomic():
        supp.numero_commande, supp.numero_origine = supp.numero_origine, None   # retour au numéro d'origine
        supp.commande_parent, supp.numero_supplement = None, 0
        supp.titre = ''                                               # titre automatique régénéré par save()
        supp.save()
    log_user_action(user, "Détachement supplément commande", f"« {libelle} » redevient la {supp.libelle_base} ({supp.exercice})", request)
    messages.success(request, f"✅ « {libelle} » est redevenu une commande à part entière ({supp.libelle_base}).")
    return redirect('inventaire:detail_commande', commande_id=parent_id)
