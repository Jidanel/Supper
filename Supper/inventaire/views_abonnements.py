# inventaire/views_abonnements.py
# SAISIE DES QUITTANCES / REÇUS DE VERSEMENT D'ABONNEMENT (postes de péage).
# Le total du mois alimente la ligne 6 « Abonnements du mois » du compte d'emploi et chaque pièce
# figure dans le tableau B (collecte et reversements) du même document.

import csv  # Export CSV
import os  # Extension du fichier joint
import re  # Validation du mois
from datetime import date  # Date du jour

from django.contrib import messages  # Messages utilisateur
from django.contrib.auth.decorators import login_required  # Accès authentifié
from django.core.paginator import Paginator  # Pagination de la liste
from django.db import IntegrityError, transaction  # Unicité du numéro de pièce
from django.db.models import Count, Sum  # Synthèses par poste
from django.http import HttpResponse  # Export CSV
from django.shortcuts import get_object_or_404, redirect, render  # Raccourcis
from django.urls import reverse  # Résolution des URL
from django.utils import timezone  # Date du jour locale
from django.views.decorators.http import require_POST  # Suppression en POST uniquement

from accounts.models import Poste  # Postes
from common.permissions import check_poste_access, get_postes_accessibles, has_permission, is_admin_user  # Sécurité
from common.utils import log_user_action  # Journalisation
from inventaire.models import Quittancement  # Pour éviter un numéro déjà utilisé comme quittance
from inventaire.models_cloture import ClotureMensuelle, QuittanceAbonnement, StatutCloture, TypePieceAbonnement  # Modèles


EXTENSIONS_OK = {'.jpg', '.jpeg', '.png', '.gif', '.pdf'}  # Formats acceptés pour la pièce jointe
TAILLE_MAX = 5 * 1024 * 1024  # 5 Mo maximum


def _erreur_fichier(fichier):
    """Message d'erreur si le fichier joint est absent, trop gros ou d'un format non autorisé ; sinon None."""
    if fichier is None:
        return "L'image (ou le PDF) de la quittance / du reçu est obligatoire."
    if fichier.size > TAILLE_MAX:
        return f"Fichier trop volumineux ({fichier.size / (1024 * 1024):.1f} Mo). Maximum : 5 Mo."
    if os.path.splitext(fichier.name)[1].lower() not in EXTENSIONS_OK:
        return "Format non autorisé. Formats acceptés : JPG, PNG, GIF, PDF."
    return None


def _peut_saisir(user):
    """Saisie / suppression : même droit que la saisie des quittances péage."""
    return user.is_superuser or has_permission(user, 'peut_saisir_quittance_peage')


def _peut_voir(user):
    """Consultation : droit de saisie, de liste ou de compte d'emploi."""
    return (_peut_saisir(user) or has_permission(user, 'peut_voir_liste_quittances_peage')
            or has_permission(user, 'peut_voir_compte_emploi'))


def _mois_signe(poste, mois):
    """True si le compte d'emploi du mois est déjà signé (verrouillé : plus de modification des pièces)."""
    return ClotureMensuelle.objects.filter(poste=poste, type_document='compte_emploi', mois=mois,
                                           statut=StatutCloture.SIGNE).exists()


@login_required
def quittances_abonnement(request):
    """GET : choix du poste et du mois + liste des pièces. POST : ajout d'une pièce."""
    user = request.user
    if not _peut_voir(user):
        log_user_action(user, "ACCÈS REFUSÉ - Quittances d'abonnement", "Permission manquante", request)
        messages.error(request, "Vous n'avez pas la permission d'accéder aux quittances d'abonnement.")
        return redirect('common:dashboard')
    mois = request.POST.get('mois') or request.GET.get('mois') or timezone.localdate().strftime('%Y-%m')
    if not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', mois):
        mois = timezone.localdate().strftime('%Y-%m')  # Mois invalide : mois courant
    postes = get_postes_accessibles(user, type_poste='peage').select_related('region').order_by('region__nom', 'nom')
    poste_id = request.POST.get('poste') or request.GET.get('poste')
    poste = postes.filter(pk=poste_id).first() if poste_id and str(poste_id).isdigit() else None
    peut_saisir, signe = _peut_saisir(user), False

    if poste is not None:
        signe = _mois_signe(poste, mois)
    if request.method == 'POST':
        if not peut_saisir or poste is None or not check_poste_access(user, poste):
            messages.error(request, "Saisie non autorisée pour ce poste.")
            return redirect(request.path)
        if signe:
            messages.error(request, "Le compte d'emploi de ce mois est signé : aucune pièce ne peut être ajoutée.")
        else:
            erreurs, numero = [], (request.POST.get('numero_piece') or '').strip()
            brut = re.sub(r'[\s ]', '', request.POST.get('montant') or '')
            try:
                date_piece = date.fromisoformat(request.POST.get('date_piece') or '')
            except ValueError:
                date_piece, _ = None, erreurs.append("Date invalide.")
            if not brut.isdigit() or int(brut) <= 0:
                erreurs.append("Le montant doit être un entier positif (FCFA).")
            if not numero:
                erreurs.append("Le numéro de la quittance / du reçu est obligatoire.")
            elif Quittancement.objects.filter(numero_quittance__iexact=numero).exists():
                erreurs.append("Ce numéro est déjà utilisé par une quittance de recettes.")
            fichier = request.FILES.get('image_piece')
            erreur_fichier = _erreur_fichier(fichier)
            if erreur_fichier:
                erreurs.append(erreur_fichier)
            type_piece = request.POST.get('type_piece')
            if type_piece not in TypePieceAbonnement.values:
                erreurs.append("Type de pièce invalide.")
            if erreurs:
                for e in erreurs:
                    messages.error(request, e)
            else:
                try:
                    with transaction.atomic():
                        piece = QuittanceAbonnement.objects.create(
                            poste=poste, mois=mois, type_piece=type_piece, numero_piece=numero, date_piece=date_piece,
                            montant=int(brut), observations=(request.POST.get('observations') or '').strip(), image_piece=fichier, saisi_par=user)
                except IntegrityError:
                    messages.error(request, "Ce numéro de pièce existe déjà.")
                else:
                    log_user_action(user, "AJOUT_QUITTANCE_ABONNEMENT",
                                    f"{poste.nom} {mois} | {piece.get_type_piece_display()} {numero} | {int(brut)} FCFA", request)
                    messages.success(request, f"Pièce {numero} enregistrée ({int(brut):,} FCFA).".replace(',', ' '))
        return redirect(f"{reverse('inventaire:quittances_abonnement')}?poste={poste.pk if poste else ''}&mois={mois}")

    pieces = list(QuittanceAbonnement.objects.filter(poste=poste, mois=mois).select_related('saisi_par')) if poste else []
    return render(request, 'inventaire/quittances_abonnement.html', {
        'postes': postes, 'poste': poste, 'mois': mois, 'pieces': pieces, 'total': sum(p.montant for p in pieces),
        'peut_saisir': peut_saisir, 'signe': signe, 'est_admin': is_admin_user(user), 'sans_image': sum(1 for p in pieces if not p.image_piece), 'types': TypePieceAbonnement.choices,
        'aujourdhui': timezone.localdate().isoformat(), 'title': "Quittances d'abonnement"})


@login_required
@require_POST
def supprimer_quittance_abonnement(request, pk):
    """Supprime une pièce (droit de saisie, accès au poste, compte d'emploi du mois non signé)."""
    piece = get_object_or_404(QuittanceAbonnement.objects.select_related('poste'), pk=pk)
    retour = f"{reverse('inventaire:quittances_abonnement')}?poste={piece.poste_id}&mois={piece.mois}"
    admin = is_admin_user(request.user)  # Administrateur : suppression à tout moment (même mois signé)
    if not admin and (not _peut_saisir(request.user) or not check_poste_access(request.user, piece.poste)):
        messages.error(request, "Suppression non autorisée.")
    elif not admin and _mois_signe(piece.poste, piece.mois):
        messages.error(request, "Le compte d'emploi de ce mois est signé : seul un administrateur peut supprimer cette pièce.")
    else:
        log_user_action(request.user, "SUPPRESSION_QUITTANCE_ABONNEMENT",
                        f"{piece.poste.nom} {piece.mois} | {piece.numero_piece} | {piece.montant} FCFA"
                        + (" | mois signé (admin)" if _mois_signe(piece.poste, piece.mois) else ""), request)
        if piece.image_piece:
            piece.image_piece.delete(save=False)  # Supprime aussi le fichier joint
        piece.delete()
        messages.success(request, "Pièce supprimée.")
    return redirect(retour)


@login_required
@require_POST
def joindre_image_abonnement(request, pk):
    """Ajoute ou remplace l'image d'une pièce existante (pièces saisies avant l'obligation de joindre l'image)."""
    piece = get_object_or_404(QuittanceAbonnement.objects.select_related('poste'), pk=pk)
    retour = f"{reverse('inventaire:quittances_abonnement')}?poste={piece.poste_id}&mois={piece.mois}"
    if not _peut_saisir(request.user) or not check_poste_access(request.user, piece.poste):
        messages.error(request, "Action non autorisée.")
        return redirect(retour)
    if _mois_signe(piece.poste, piece.mois):
        messages.error(request, "Le compte d'emploi de ce mois est signé : modification impossible.")
        return redirect(retour)
    fichier = request.FILES.get('image_piece')
    erreur = _erreur_fichier(fichier)
    if erreur:
        messages.error(request, erreur)
        return redirect(retour)
    if piece.image_piece:
        piece.image_piece.delete(save=False)  # Remplacement : l'ancien fichier est supprimé
    piece.image_piece = fichier
    piece.save(update_fields=['image_piece'])
    log_user_action(request.user, "IMAGE_QUITTANCE_ABONNEMENT", f"{piece.poste.nom} {piece.mois} | {piece.numero_piece}", request)
    messages.success(request, "Image enregistrée.")
    return redirect(retour)


def _filtrer(request, postes):
    """Applique les filtres GET : poste, région, période (dates de la pièce), mois du compte d'emploi, type, N°, montant mini.
    Retourne (queryset filtré limité aux postes accessibles, dictionnaire des filtres pour le formulaire)."""
    g = request.GET
    qs = QuittanceAbonnement.objects.filter(poste__in=postes).select_related('poste', 'poste__region', 'saisi_par')
    f = {k: (g.get(k) or '').strip() for k in ('poste', 'region', 'date_debut', 'date_fin', 'mois', 'type_piece', 'numero', 'montant_min')}
    if f['poste'].isdigit():
        qs = qs.filter(poste_id=int(f['poste']))
    if f['region'].isdigit():
        qs = qs.filter(poste__region_id=int(f['region']))
    for cle, champ in (('date_debut', 'date_piece__gte'), ('date_fin', 'date_piece__lte')):
        try:
            qs = qs.filter(**{champ: date.fromisoformat(f[cle])})
        except ValueError:
            f[cle] = ''  # Date invalide ignorée
    if re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', f['mois']):
        qs = qs.filter(mois=f['mois'])
    if f['type_piece'] in TypePieceAbonnement.values:
        qs = qs.filter(type_piece=f['type_piece'])
    if f['numero']:
        qs = qs.filter(numero_piece__icontains=f['numero'])
    if f['montant_min'].isdigit():
        qs = qs.filter(montant__gte=int(f['montant_min']))
    return qs.order_by('-date_piece', 'poste__nom', '-id'), f


@login_required
def liste_abonnements(request):
    """Liste des quittances / reçus d'abonnement : un poste, une région ou tous les postes, sur la période choisie.
    Cartes de synthèse, totaux par poste, détail paginé et export CSV (mêmes filtres)."""
    user = request.user
    if not _peut_voir(user):
        log_user_action(user, "ACCÈS REFUSÉ - Liste abonnements", "Permission manquante", request)
        messages.error(request, "Vous n'avez pas la permission de voir les abonnements.")
        return redirect('common:dashboard')
    postes = get_postes_accessibles(user, type_poste='peage').select_related('region').order_by('region__nom', 'nom')
    qs, f = _filtrer(request, postes)

    if request.GET.get('export') == 'csv':  # Export du détail filtré
        reponse = HttpResponse(content_type='text/csv; charset=utf-8')
        reponse['Content-Disposition'] = 'attachment; filename="abonnements.csv"'
        reponse.write('\ufeff')  # BOM pour Excel
        w = csv.writer(reponse, delimiter=';')
        w.writerow(['Date', 'Poste', 'Région', 'Mois compte d\'emploi', 'Type', 'N° pièce', 'Montant (FCFA)', 'Observations', 'Saisi par'])
        for q in qs:
            w.writerow([q.date_piece.strftime('%d/%m/%Y'), q.poste.nom, q.poste.region or '', q.mois, q.get_type_piece_display(),
                        q.numero_piece, q.montant, q.observations, getattr(q.saisi_par, 'nom_complet', '')])
        log_user_action(user, "EXPORT_ABONNEMENTS", f"{qs.count()} pièces", request)
        return reponse

    agregat = qs.aggregate(total=Sum('montant'), nombre=Count('id'))
    par_poste = list(qs.values('poste__nom', 'poste__region__nom', 'poste_id').annotate(
        nombre=Count('id'), total=Sum('montant')).order_by('poste__region__nom', 'poste__nom'))
    for ligne in par_poste:  # Ventilation du total par type de pièce
        details = qs.filter(poste_id=ligne['poste_id']).values('type_piece').annotate(t=Sum('montant'))
        ligne['quittances'] = sum(d['t'] for d in details if d['type_piece'] == 'quittance')
        ligne['recus'] = sum(d['t'] for d in details if d['type_piece'] == 'recu')
    total, nombre = agregat['total'] or 0, agregat['nombre'] or 0
    page = Paginator(qs, 50).get_page(request.GET.get('page') or 1)
    from accounts.models import Region  # Filtre région
    parametres = request.GET.copy()
    parametres.pop('page', None)  # Conserve les filtres dans les liens de pagination / export
    return render(request, 'inventaire/liste_abonnements.html', {
        'postes': postes, 'regions': Region.objects.order_by('nom'), 'f': f, 'page': page, 'par_poste': par_poste,
        'total': total, 'nombre': nombre, 'nb_postes': len(par_poste), 'moyenne': int(total / nombre) if nombre else 0,
        'types': TypePieceAbonnement.choices, 'parametres': parametres.urlencode(), 'peut_saisir': _peut_saisir(user), 'est_admin': is_admin_user(user),
        'title': "Liste des abonnements"})
