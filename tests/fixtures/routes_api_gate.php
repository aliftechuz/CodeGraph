<?php
declare(strict_types=1);

use Illuminate\Support\Facades\Route;
use App\Http\Middleware\JwtClientAuthMiddleware;
use App\Http\Controllers\ApiGate\CB\CbController;
use App\Http\Controllers\ApiGate\Egov\EgovController;
use App\Http\Controllers\ApiGate\CB\CbClaimsController;
use App\Http\Controllers\ApiGate\CB\CbAddressController;
use App\Http\Controllers\ApiGate\CB\CbScoringsController;
use App\Http\Controllers\ApiGate\Client\ClientController;
use App\Http\Controllers\ApiGate\CB\CbAgreementsController;
use App\Http\Controllers\ApiGate\Scoring\ScoringController;
use App\Http\Controllers\ApiGate\Crif\CrifScoringsController;
use Alifuz\Opentracing\Middlewares\StartOpentracingMiddleware;
use App\Http\Controllers\ApiGate\Gulchatay\GulchatayController;
use App\Http\Controllers\ApiGate\PreScoring\PreScoringController;
use App\Http\Controllers\ApiGate\Client\ClientLimitsStatusController;
use App\Http\Controllers\ApiGate\Application\ApplicationAutoReviewController;

/*
|--------------------------------------------------------------------------
| API Routes
|--------------------------------------------------------------------------
|
| Here is where you can register API routes for your application. These
| routes are loaded by the RouteServiceProvider within a group which
| is assigned the "api" middleware group. Enjoy building your API!
|
 */

Route::prefix('cb')
    ->group(function () {
        Route::get('ban-status/check', [CbController::class, 'checkClientBanStatus'])->middleware(StartOpentracingMiddleware::class);
        Route::post('cb_address/get-by-pinfl', [CbAddressController::class, 'getByPinfl']);
        Route::get('cb_address/get-permanent-by-client', [CbAddressController::class, 'getPermanentAddressByClientId']);

        Route::get('cb_agreements', [CbAgreementsController::class, 'index']);
        Route::post('cb_agreements', [CbAgreementsController::class, 'store']);
        Route::post('cb_agreement', [CbAgreementsController::class, 'storeCbAgreement']);
        Route::delete('cb_agreements', [CbAgreementsController::class, 'destroy']);

        Route::get('cb_claims', [CbClaimsController::class, 'index']); // Получение клеймов: ?client_id=X (физ лица) или ?merchant_id=X (юр лица)
        Route::post('cb_claims', [CbClaimsController::class, 'store']); // Создание клейма для физ лица
        Route::post('cb_claims/legal', [CbClaimsController::class, 'storeLegal']); // Создание клейма для юр лица
        Route::post('cb_claims/expire', [CbClaimsController::class, 'expire']); // Expire клейма (физ и юр лица)
        Route::post('cb_claims/expire-immediately', [CbClaimsController::class, 'expireImmediately']); // Expire клейма сразу с дефолтной причиной
        Route::post('cb_claims/expire-legal', [CbClaimsController::class, 'expireLegal']);

        Route::get('cb_scorings', [CbScoringsController::class, 'index']);
        Route::post('cb_scorings/legal', [CbScoringsController::class, 'store']); // Запрос отчёта для юр лица
        Route::get('cb_scorings/{cb_scoring_id}/status', [CbScoringsController::class, 'creditReportStatusLegal']); // Получение статуса отчёта из KATM

    });

Route::prefix('crif')
    ->group(function () {
        Route::post('nae', [CrifScoringsController::class, 'newApplicationEnquiryRequest'])->middleware(StartOpentracingMiddleware::class);
        Route::get('request', [CrifScoringsController::class, 'getCrifRequestByApplicationId']);
    });

Route::prefix('gulchatay')
    ->group(function () {
        Route::post('payload', [GulchatayController::class, 'getGulchatayScoring'])->middleware(StartOpentracingMiddleware::class); // убрать после переноса авторевю
        Route::post('application/suspicious-score', [GulchatayController::class, 'applicationSuspiciousScore'])->middleware(StartOpentracingMiddleware::class); // убрать после переноса авторевю
        Route::post('recover-limit-by-credit-status', [PreScoringController::class, 'recoverLimitByCreditStatus'])->middleware(StartOpentracingMiddleware::class);
        Route::post('credits/update-limit', [GulchatayController::class, 'updateLimit'])->middleware(StartOpentracingMiddleware::class);
    });

Route::prefix('prescoring')
    ->group(function () {
        Route::post('/nasiya', [PreScoringController::class, 'preScore'])->middleware(StartOpentracingMiddleware::class);
        Route::post('/merchant-client', [PreScoringController::class, 'preScoreMerchant'])->middleware(StartOpentracingMiddleware::class);
        Route::post('/alifshop', [PreScoringController::class, 'preScoringAlifshop'])->middleware(StartOpentracingMiddleware::class);
        Route::post('/acceptance', [PreScoringController::class, 'checkPreScoringAcceptance']);
        Route::post('/merchant', [PreScoringController::class, 'preScoreMerchant'])->middleware(StartOpentracingMiddleware::class);
//        Route::post('upgrade-limit', [PreScoringController::class, 'upgradeLimit'])->middleware(StartOpentracingMiddleware::class);
//        Route::post('recover-limit', [PreScoringController::class, 'recoverLimit'])->middleware(StartOpentracingMiddleware::class);
        Route::get('{client_id}/reject-reasons', [PreScoringController::class, 'getRejectReasons']);
    });

Route::prefix('scoring')
    ->group(function () {
        Route::post('/acceptance', [ScoringController::class, 'checkScoringAcceptance']);
        Route::post('/merchant-client', [ScoringController::class, 'merchantClientScoring'])->middleware(StartOpentracingMiddleware::class);
    });

Route::prefix('egov')
    ->group(function () {
        //law
        Route::get('address', [EgovController::class, 'getAddressByClientId']);

    });

// для Broker и Texnomart
Route::prefix('application/broker')
    ->group(function () {
        Route::post('auto-review', [ApplicationAutoReviewController::class, 'applicationAutoReview'])->middleware(StartOpentracingMiddleware::class);
    });

// Универсальный роут для проверки бан-статуса клиента (для всех сервисов)
Route::prefix('client')
    ->group(function () {
        Route::get('ban-status', [ClientController::class, 'checkBanStatus'])->middleware(StartOpentracingMiddleware::class);
    });

// Роут для получения лимитов и статуса клиента по JWT токену
Route::get('client/limits-and-status', [ClientLimitsStatusController::class, 'getLimitsAndStatus'])
    ->middleware([JwtClientAuthMiddleware::class, StartOpentracingMiddleware::class]);

